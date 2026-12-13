"""Build v3.9.3 from the verified v3.9.2 runtime.

Python 3.12 + PyInstaller 6.22.2. The normal .spec remains a full-source build.
Only our Python modules, the entry script and Windows version resource change.
"""
import argparse
import hashlib
import io
import marshal
from pathlib import Path
import struct
import sys
import zlib
import zipfile
from PyInstaller.archive.readers import CArchiveReader
from PyInstaller.archive.writers import CArchiveWriter, ZlibArchiveWriter
from PyInstaller.utils.win32.versioninfo import load_version_info_from_text_file, write_version_info_to_executable
from PyInstaller.utils.win32.winutils import update_exe_pe_checksum

BASE_SHA256='DF3ED3018E425468E568AFB1D1F56A11DBECB20972443C7CF35AE01399090396'


def build(base,output,work):
    base,output,work=Path(base),Path(output),Path(work)
    assert sys.version_info[:2]==(3,12), 'Use Python 3.12 to match the existing runtime'
    raw=base.read_bytes()
    assert hashlib.sha256(raw).hexdigest().upper()==BASE_SHA256, 'Unexpected base runtime'
    work.mkdir(parents=True,exist_ok=True)
    output.parent.mkdir(parents=True,exist_ok=True)
    source=Path(__file__).parent
    archive=CArchiveReader(str(base));pyz=archive.open_embedded_archive('PYZ.pyz')
    changed=('safety','network','portal','service_guard')
    code={};entries=[]
    for name,(kind,*_) in pyz.toc.items():
        if kind==3:
            entries.append((name,None,'PYMODULE'));continue
        code[name]=pyz.extract(name)
        path=name.replace('.','/')+('/__init__.py' if kind==1 else '.py')
        entries.append((name,path,'PYMODULE'))
    for name in changed:
        code[name]=compile((source/(name+'.py')).read_text(encoding='utf-8'),name+'.py','exec',optimize=1)
        if name not in pyz.toc:entries.append((name,name+'.py','PYMODULE'))
    # All new standard-library imports must already exist in the trusted runtime.
    with zipfile.ZipFile(io.BytesIO(archive.extract('base_library.zip'))) as z:
        base_modules=set(z.namelist())
    for name in ('uuid','traceback','logging.handlers','sqlite3','threading','http.server','socketserver','mimetypes','secrets','hmac'):
        assert name in pyz.toc or name.replace('.','/')+'.pyc' in base_modules,name
    new_pyz=work/'PYZ.pyz'
    ZlibArchiveWriter(str(new_pyz),entries,code)
    replacements={'PYZ.pyz':new_pyz.read_bytes(),
                  'app':marshal.dumps(compile((source/'app.py').read_text(encoding='utf-8'),'app.py','exec',optimize=1))}
    # Retain the original bootloader, icon and manifest; update the version.
    output.write_bytes(raw[:archive._start_offset])
    write_version_info_to_executable(str(output),load_version_info_from_text_file(str(source/'version_info.txt')))
    with output.open('ab') as target:
        start=target.tell();toc=[]
        for name,(old_offset,compressed_length,data_length,compressed,kind) in archive.toc.items():
            offset=target.tell()-start
            if name in replacements:
                data=replacements[name];data_length=len(data)
                data=zlib.compress(data,9) if compressed else data
                compressed_length=len(data)
            else:
                data=raw[archive._start_offset+old_offset:archive._start_offset+old_offset+compressed_length]
            target.write(data)
            toc.append((offset,compressed_length,data_length,compressed,kind,name))
        toc.extend((0,0,0,0,'o',option) for option in archive.options)
        toc_offset=target.tell()-start
        toc_data=CArchiveWriter._serialize_toc(toc);target.write(toc_data)
        cookie=struct.unpack(CArchiveWriter._COOKIE_FORMAT,raw[archive._end_offset-CArchiveWriter._COOKIE_LENGTH:archive._end_offset])
        _,_,_,_,pyvers,pylib=cookie
        assert pyvers==312
        length=toc_offset+len(toc_data)+CArchiveWriter._COOKIE_LENGTH
        target.write(struct.pack(CArchiveWriter._COOKIE_FORMAT,CArchiveWriter._COOKIE_MAGIC_PATTERN,
                                 length,toc_offset,len(toc_data),pyvers,pylib))
    update_exe_pe_checksum(str(output))
    # Byte-for-byte verification of every unchanged entry, including both OCR models.
    final=CArchiveReader(str(output))
    for name in archive.toc:
        if name not in replacements:assert archive.extract(name)==final.extract(name),name
    embedded=final.open_embedded_archive('PYZ.pyz')
    for name in changed:assert embedded.extract(name).co_code==code[name].co_code,name
    print('Build complete; all unchanged runtime entries verified')
    print(hashlib.sha256(output.read_bytes()).hexdigest().upper())


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('base');parser.add_argument('output');parser.add_argument('work')
    args=parser.parse_args();build(args.base,args.output,args.work)
