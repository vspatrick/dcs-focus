' Start DCS Focus in the background with the saved settings (no window, no console).
' Put a shortcut to this file in shell:startup to run it at login.
Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
folder = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = folder

If fso.FileExists(folder & "\dist\DCS Focus.exe") Then
    shell.Run """" & folder & "\dist\DCS Focus.exe"" --headless", 0, False
Else
    shell.Run "pythonw """ & folder & "\dcs_focus.py"" --headless", 0, False
End If
