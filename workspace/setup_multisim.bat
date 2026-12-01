@echo off
chcp 65001 >nul
echo ============================================
echo  Multisim 自动化接口 - 一次性权限修复
echo  (创建 HKLM\SOFTWARE\Multisim 注册表键
echo   并授予当前用户写权限)
echo ============================================
echo.

powershell -NoProfile -Command ^
  "$ErrorActionPreference='Stop';" ^
  "$user = \"$env:USERDOMAIN\$env:USERNAME\";" ^
  "Write-Host \"授权用户: $user\";" ^
  "foreach ($p in @('HKLM:\SOFTWARE\WOW6432Node\Multisim','HKLM:\SOFTWARE\Multisim')) {" ^
  "  New-Item -Path $p -Force | Out-Null;" ^
  "  $acl = Get-Acl $p;" ^
  "  $rule = New-Object System.Security.AccessControl.RegistryAccessRule($user,'FullControl','ContainerInherit','None','Allow');" ^
  "  $acl.SetAccessRule($rule);" ^
  "  Set-Acl -Path $p -AclObject $acl;" ^
  "  Write-Host \"已创建并授权: $p\";" ^
  "}"

if %errorlevel% neq 0 (
    echo.
    echo [失败] 请确认右键"以管理员身份运行"本脚本！
) else (
    echo.
    echo [成功] 修复完成，可以关闭本窗口。
)
echo.
pause