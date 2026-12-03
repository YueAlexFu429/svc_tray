' 安装开机自启: 在当前用户「启动」文件夹写一个 vbs (无窗口启动, 并拉起勾选了自启的服务)
' 用法: 双击运行; 命令行 install_autostart.vbs /silent 静默
Option Explicit
Dim sh, fso, startup, lnkPath, f, silent, exeDir, q, cmd
Set sh  = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
silent  = (InStr(LCase(WScript.Arguments.Full), "/silent") > 0)

exeDir = fso.GetParentFolderName(WScript.ScriptFullName)
startup = sh.SpecialFolders("Startup")
lnkPath = startup & "\svc_tray.vbs"
q = Chr(34)

' 用 py.exe -w (Python Launcher, 等价于 pythonw) 启动, 不写死解释器路径。
' 如果你的机器没有 py.exe, 把下面这行的 "py.exe -w" 换成 pythonw.exe 的绝对路径。
cmd = "py.exe -w " & q & q & exeDir & "\manager.py" & q & q & " --boot"

Set f = fso.CreateTextFile(lnkPath, True)
f.WriteLine "CreateObject(" & q & "WScript.Shell" & q & ").Run " & q & cmd & q & ", 0, False"
f.Close

If Not silent Then MsgBox "已安装开机自启: " & lnkPath, vbInformation, "svc_tray"
