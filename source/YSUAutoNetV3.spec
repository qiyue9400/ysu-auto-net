# Build with the dependency versions recorded in requirements-lock.txt.
from pathlib import Path
from PyInstaller.utils.hooks import collect_all

root = Path(SPECPATH)
datas = []
binaries = []
hiddenimports = ["pystray._win32"]
for package in ("playwright", "ddddocr", "onnxruntime", "customtkinter"):
    d, b, h = collect_all(package)
    # Both OCR models are bundled. Object detection is unused.
    datas += [(src, dst) for src, dst in d if not src.endswith("common_det.onnx")]
    binaries += b
    hiddenimports += h

a = Analysis([str(root / "app.py")], pathex=[str(root)], binaries=binaries,
             datas=datas, hiddenimports=hiddenimports,
             excludes=["matplotlib", "pandas", "scipy", "torch", "tensorflow", "pytest"],
             noarchive=False, optimize=1)
pyz = PYZ(a.pure)
exe = EXE(pyz, a.scripts, a.binaries, a.datas, [], name="校园网自动重连",
          debug=False, strip=False, upx=False, console=False,
          icon=str(root / "icon.ico"), version=str(root / "version_info.txt"))
