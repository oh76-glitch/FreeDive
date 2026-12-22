Set fso = CreateObject("Scripting.FileSystemObject")
Set shell = CreateObject("WScript.Shell")
baseDir = fso.GetParentFolderName(WScript.ScriptFullName)

venvPy = baseDir & "\.venv\Scripts\pythonw.exe"
If Not fso.FileExists(venvPy) Then
    venvPy = "pythonw.exe"
End If

shell.Environment("Process")("PYTHONPATH") = baseDir
shell.Run """" & venvPy & """ -m freedive", 0, False
