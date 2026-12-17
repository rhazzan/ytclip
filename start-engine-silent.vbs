' Start the ytclip engine with no console window.
' Put a shortcut to this file in shell:startup to have it run at login.

Set shell = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
here = fso.GetParentFolderName(WScript.ScriptFullName)
shell.CurrentDirectory = fso.BuildPath(here, "server")
shell.Run "pythonw ytclip_server.py", 0, False
