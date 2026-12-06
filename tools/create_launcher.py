"""Build a relocatable Windows GUI launcher from pip's bundled distlib stub."""
from io import BytesIO
from pathlib import Path
import zipfile

import pip._vendor.distlib

ROOT=Path(__file__).resolve().parents[1]
STUB=Path(pip._vendor.distlib.__file__).parent
SCRIPT="""import sys
from pathlib import Path
root=Path(sys.argv[0]).resolve().parent
sys.path.insert(0,str(root))
from main import main
main()
"""

def build_launcher(output_dir=ROOT):
    output_dir=Path(output_dir)
    # The project ships the distlib launcher license. Some pip releases
    # omit LICENSE.txt from their vendored distlib package directory.
    license_file=ROOT/"LAUNCHER-LICENSE.txt"
    license_data=license_file.read_bytes()
    if not license_data.strip():
        raise RuntimeError("Missing Windows launcher license text")
    stub=(STUB/"w64.exe").read_bytes()
    if not stub.startswith(b"MZ"):
        raise RuntimeError("Invalid Windows launcher resource")
    stream=BytesIO()
    with zipfile.ZipFile(stream,"w",zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("__main__.py",SCRIPT)
    launcher=stub+b'#!<launcher_dir>\\.venv\\Scripts\\pythonw.exe\n'+stream.getvalue()
    output_dir.mkdir(parents=True,exist_ok=True)
    license_target=output_dir/"LAUNCHER-LICENSE.txt"
    if license_target.resolve()!=license_file.resolve():
        license_target.write_bytes(license_data)
    path=output_dir/"AITaskAgent.exe"
    path.write_bytes(launcher)
    return path


def main():
    print("Created relocatable Windows launcher:",build_launcher())

if __name__=="__main__":
    main()

