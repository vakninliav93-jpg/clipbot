@echo off
cd /d "%~dp0"
powershell -NoProfile -Command "$s=(New-Object -ComObject WScript.Shell).CreateShortcut([Environment]::GetFolderPath('Desktop')+'\ClipBot.lnk'); $s.TargetPath='%~dp0ClipBot.bat'; $s.WorkingDirectory='%~dp0'; $s.IconLocation='shell32.dll,115'; $s.Save()"
echo Done! ClipBot shortcut was added to your Desktop.
pause
