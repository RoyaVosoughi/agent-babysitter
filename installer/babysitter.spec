# PyInstaller: packs babysitter.py together with Python. Run through build.ps1.
import re
from pathlib import Path
from PyInstaller.utils.win32.versioninfo import (
    FixedFileInfo, StringFileInfo, StringStruct, StringTable, VarFileInfo, VarStruct, VSVersionInfo)

ROOT = Path(SPECPATH).parent
ICON = str(ROOT / "icon.ico")
VERSION = re.search(r'^VERSION = "(.+)"', (ROOT / "babysitter.py").read_text("utf-8"), re.M).group(1)
numbers = tuple(int(n) for n in VERSION.split(".")) + (0,)
info = VSVersionInfo(
    ffi=FixedFileInfo(filevers=numbers, prodvers=numbers),
    kids=[StringFileInfo([StringTable("040904B0", [
              StringStruct("CompanyName", "Roya Vosoughi"),
              StringStruct("FileDescription", "Agent Babysitter"),
              StringStruct("FileVersion", VERSION),
              StringStruct("ProductName", "Agent Babysitter"),
              StringStruct("ProductVersion", VERSION)])]),
          VarFileInfo([VarStruct("Translation", [1033, 1200])])])

a = Analysis([str(ROOT / "babysitter.py")], datas=[(ICON, ".")], hiddenimports=["pystray._win32"])
pyz = PYZ(a.pure)
# The same app twice: without a terminal window (tray and windows), and with one (hooks, commands).
window = EXE(pyz, a.scripts, [], exclude_binaries=True, name="AgentBabysitter",
             console=False, icon=ICON, version=info, upx=False)
cli = EXE(pyz, a.scripts, [], exclude_binaries=True, name="babysitter-cli",
          console=True, icon=ICON, version=info, upx=False)
COLLECT(window, cli, a.binaries, a.datas, name="AgentBabysitter", upx=False)
