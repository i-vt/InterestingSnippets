' PrivilegeEscalation.vbs
' Stage: admin check & UAC self-elevation (unchanged from original)
Option Explicit

Dim objShell, objShellApp, strScriptPath, intAdmin
Set objShell = CreateObject("WScript.Shell")
strScriptPath = WScript.ScriptFullName

' Check administrative privileges
intAdmin = objShell.Run("net session", 0, True)

If intAdmin <> 0 Then
    ' Not elevated - relaunch self through UAC
    Set objShellApp = CreateObject("Shell.Application")
    objShellApp.ShellExecute "wscript.exe", _
        Chr(34) & strScriptPath & Chr(34), "", "runas", 1
    WScript.Quit(0)
End If
