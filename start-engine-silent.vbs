' Start the ytclip engine with no console window.
' Drop a shortcut to this file into shell:startup to have it run at login.

Set shell = CreateObject("WScript.Shell")
shell.CurrentDirectory = "C:\Users\PC\ytclip\server"
shell.Run "pythonw ytclip_server.py", 0, False
