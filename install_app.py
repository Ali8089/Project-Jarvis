"""Put a "Jarvis" icon on the desktop and in the Start menu: python install_app.py"""

import subprocess
from pathlib import Path

from PIL import Image, ImageDraw

ROOT = Path(__file__).parent
ICON = ROOT / "jarvis" / "ui" / "jarvis.ico"

img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
d = ImageDraw.Draw(img)
d.rounded_rectangle((0, 0, 255, 255), radius=52, fill="black")
d.ellipse((48, 48, 208, 208), outline="white", width=18)
img.save(ICON, sizes=[(16, 16), (32, 32), (48, 48), (64, 64), (128, 128), (256, 256)])


def quote(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


script = f"""
$shell = New-Object -ComObject WScript.Shell
foreach ($dir in [Environment]::GetFolderPath('Desktop'), [Environment]::GetFolderPath('Programs')) {{
    $link = $shell.CreateShortcut((Join-Path $dir 'Jarvis.lnk'))
    $link.TargetPath = {quote(ROOT / ".venv" / "Scripts" / "pythonw.exe")}
    $link.Arguments = '-m jarvis.app'
    $link.WorkingDirectory = {quote(ROOT)}
    $link.IconLocation = {quote(ICON)}
    $link.Save()
    Write-Output (Join-Path $dir 'Jarvis.lnk')
}}
"""
subprocess.run(["powershell", "-NoProfile", "-Command", script], check=True)
