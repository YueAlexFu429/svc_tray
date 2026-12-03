' 卸载开机自启: 删除 启动文件夹 里的 svc_tray.vbs
' 用法: 双击运行; 命令行 uninstall_autostart.vbs /silent 静默
Option Explicit
Dim sh, fso, p, silent
Set sh  = CreateObject("WScript.Shell")
Set fso = CreateObject("Scripting.FileSystemObject")
silent  = (InStr(LCase(WScript.Arguments.Full), "/silent") > 0)

p = sh.SpecialFolders("Startup") & "\svc_tray.vbs"
If fso.FileExists(p) Then
  fso.DeleteFile p, True
  If Not silent Then MsgBox "已移除开机自启", vbInformation, "svc_tray"
Else
  If Not silent Then MsgBox "未找到自启项 (本来就没装)", vbExclamation, "svc_tray"
End If
