param(
  [Parameter(Mandatory=$true)][string]$Action,
  [int]$X = 0,
  [int]$Y = 0,
  [int]$Count = 0,
  [string]$Text = "",
  [string]$Out = ""
)
# Athelia Rune UI driver: focuses the athelia window, temporarily minimizes the host
# Electron OpenCode window (never kills it), performs one action, captures screenshots, restores.
Add-Type -AssemblyName System.Drawing
Add-Type -AssemblyName System.Windows.Forms
Add-Type @"
using System; using System.Runtime.InteropServices; using System.Text;
public class AU {
  [StructLayout(LayoutKind.Sequential)] public struct RECT { public int L,T,R,B; }
  [StructLayout(LayoutKind.Sequential)] public struct POINT { public int X,Y; }
  [DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern bool GetClientRect(IntPtr h, out RECT r);
  [DllImport("user32.dll")] public static extern bool ClientToScreen(IntPtr h, ref POINT p);
  [DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindow(IntPtr h, int n);
  [DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
  [DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
  [DllImport("user32.dll")] public static extern void mouse_event(uint f, uint dx, uint dy, int d, UIntPtr e);
  [DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
  [DllImport("user32.dll")] public static extern int GetWindowText(IntPtr h, StringBuilder s, int n);
  [DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
  [DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(IntPtr h, out uint pid);
  public delegate bool EnumProc(IntPtr h, IntPtr l);
  [DllImport("user32.dll")] public static extern bool EnumWindows(EnumProc cb, IntPtr l);
  [DllImport("user32.dll")] public static extern bool GetWindowLongPtr(IntPtr h, int idx);
  public static System.Collections.Generic.List<IntPtr> Visible() {
    var list = new System.Collections.Generic.List<IntPtr>();
    EnumWindows((h, l) => { if (IsWindowVisible(h) && IsWindowVisible(h) && GetWindowTextLength(h) > 0) list.Add(h); return true; }, IntPtr.Zero);
    return list;
  }
  [DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowTextLength(IntPtr h);
  [DllImport("user32.dll")] public static extern bool ShowWindowAsync(IntPtr h, int n);
}
"@
[AU]::SetProcessDPIAware() | Out-Null

function Get-Rune {
  for ($i = 0; $i -lt 25; $i++) {
    $p = Get-Process -Name "athelia" -ErrorAction SilentlyContinue | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle } | Sort-Object WorkingSet64 -Descending | Select-Object -First 1
    if ($p) { return $p }
    Start-Sleep -Milliseconds 300
  }
  throw "no athelia window"
}
$rune = Get-Rune
$h = $rune.MainWindowHandle
$hidden = New-Object System.Collections.Generic.List[IntPtr]
try {
  if ($Action -ne "info") {
    # Minimize every other visible top-level window (host Electron, browser, explorer), remember them,
    # then bring Rune forward, capture, and restore them in finally.
    foreach ($w in [AU]::Visible()) {
      if ($w -eq $h) { continue }
      $pidW = [uint32]0
      [AU]::GetWindowThreadProcessId($w, [ref]$pidW) | Out-Null
      $proc = Get-Process -Id $pidW -ErrorAction SilentlyContinue
      if (-not $proc) { continue }
      if ($proc.ProcessName -match '^(explorer|TextInputHost|ShellExperienceHost|StartMenuExperienceHost|SearchHost|WindowsTerminal|pwsh|powershell)$') { continue }
      if ($w -eq $rune.MainWindowHandle) { continue }
      [AU]::ShowWindowAsync($w, 6) | Out-Null
      $hidden.Add($w)
    }
    Start-Sleep -Milliseconds 500
    [AU]::ShowWindowAsync($h, 9) | Out-Null
    [AU]::ShowWindow($h, 9) | Out-Null
    [AU]::SetForegroundWindow($h) | Out-Null
    Start-Sleep -Milliseconds 450
  }
  $r = New-Object AU+RECT
  [AU]::GetWindowRect($h, [ref]$r) | Out-Null
  $ox = $r.L; $oy = $r.T; $ww = $r.R - $r.L; $wh = $r.B - $r.T

  function Shot-Window([string]$path) {
    $dir = Split-Path -Parent $path
    if ($dir -and -not (Test-Path $dir)) { New-Item -ItemType Directory -Path $dir -Force | Out-Null }
    $rr = New-Object AU+RECT
    [AU]::GetWindowRect($h, [ref]$rr) | Out-Null
    $bmp = New-Object System.Drawing.Bitmap ($rr.R - $rr.L), ($rr.B - $rr.T)
    $g = [System.Drawing.Graphics]::FromImage($bmp)
    $g.CopyFromScreen($rr.L, $rr.T, 0, 0, $bmp.Size)
    $bmp.Save($path, [System.Drawing.Imaging.ImageFormat]::Png)
    $g.Dispose(); $bmp.Dispose()
    Write-Output "SHOT $path $((Get-Item $path).Length)"
  }
  function Click-At([int]$cx, [int]$cy) {
    [AU]::SetCursorPos([int]$cx, [int]$cy) | Out-Null
    Start-Sleep -Milliseconds 120
    [AU]::mouse_event(2, 0, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 40
    [AU]::mouse_event(4, 0, 0, 0, [UIntPtr]::Zero); Start-Sleep -Milliseconds 120
  }

  switch ($Action) {
    "info" {
      Write-Output "rune_pid=$($rune.Id) hwnd=$h rect=$($r.L),$($r.T),$($r.R),$($r.B) size=${ww}x${wh} title=$($rune.MainWindowTitle)"
    }
    "shot" {
      Shot-Window $Out
    }
    "screen" {
      $b = [System.Windows.Forms.SystemInformation]::VirtualScreen
      $bmp = New-Object System.Drawing.Bitmap $b.Width, $b.Height
      $g = [System.Drawing.Graphics]::FromImage($bmp)
      $g.CopyFromScreen($b.Left, $b.Top, 0, 0, $bmp.Size)
      $bmp.Save($Out, [System.Drawing.Imaging.ImageFormat]::Png)
      $g.Dispose(); $bmp.Dispose()
      Write-Output "SCREEN $Out $((Get-Item $Out).Length) $($b.Width)x$($b.Height)"
    }
    "click" { Click-At ($ox + $X) ($oy + $Y); Write-Output "CLICK $($ox+$X),$($oy+$Y)" }
    "wheel" {
      [AU]::SetCursorPos([int]($ox + $X), [int]($oy + $Y)) | Out-Null
      Start-Sleep -Milliseconds 200
      $n = if ($Count -eq 0) { 4 } else { [Math]::Abs($Count) }
      $delta = if ($Count -lt 0) { 120 } else { -120 }
      for ($i = 0; $i -lt $n; $i++) { [AU]::mouse_event(0x0800, 0, 0, $delta, [UIntPtr]::Zero); Start-Sleep -Milliseconds 70 }
      Write-Output "WHEEL $Count"
    }
    "paste" {
      [System.Windows.Forms.Clipboard]::SetText($Text)
      Start-Sleep -Milliseconds 80
      [System.Windows.Forms.SendKeys]::SendWait("^v")
      Start-Sleep -Milliseconds 300
      Write-Output "PASTE ok"
    }
    "clickpaste" {
      Click-At ($ox + $X) ($oy + $Y); Start-Sleep -Milliseconds 200
      [System.Windows.Forms.Clipboard]::SetText($Text)
      Start-Sleep -Milliseconds 80
      [System.Windows.Forms.SendKeys]::SendWait("^a"); Start-Sleep -Milliseconds 60
      [System.Windows.Forms.SendKeys]::SendWait("^v"); Start-Sleep -Milliseconds 300
      Write-Output "CLICKPASTE $X,$Y"
    }
    "clickwheelshot" {
      Click-At ($ox + $X) ($oy + $Y); Start-Sleep -Milliseconds 200
      $n = if ($Count -eq 0) { 4 } else { [Math]::Abs($Count) }
      $delta = if ($Count -lt 0) { 120 } else { -120 }
      for ($i = 0; $i -lt $n; $i++) { [AU]::mouse_event(0x0800, 0, 0, $delta, [UIntPtr]::Zero); Start-Sleep -Milliseconds 70 }
      Start-Sleep -Milliseconds 300
      Shot-Window $Out
    }
    "type" { [System.Windows.Forms.SendKeys]::SendWait($Text); Start-Sleep -Milliseconds 250; Write-Output "TYPE ok" }
    "key" { [System.Windows.Forms.SendKeys]::SendWait($Text); Start-Sleep -Milliseconds 250; Write-Output "KEY $Text" }
    "clicktype" {
      Click-At ($ox + $X) ($oy + $Y); Start-Sleep -Milliseconds 250
      [System.Windows.Forms.SendKeys]::SendWait($Text); Start-Sleep -Milliseconds 250
      Write-Output "CLICKTYPE $X,$Y"
    }
    "clickpasteshot" {
      Click-At ($ox + $X) ($oy + $Y); Start-Sleep -Milliseconds 200
      [System.Windows.Forms.Clipboard]::SetText($Text)
      Start-Sleep -Milliseconds 80
      [System.Windows.Forms.SendKeys]::SendWait("^a"); Start-Sleep -Milliseconds 60
      [System.Windows.Forms.SendKeys]::SendWait("^v"); Start-Sleep -Milliseconds 300
      Shot-Window $Out
    }
    "clicktypeshot" {
      Click-At ($ox + $X) ($oy + $Y); Start-Sleep -Milliseconds 250
      [System.Windows.Forms.SendKeys]::SendWait($Text); Start-Sleep -Milliseconds 250
      Shot-Window $Out
    }
    "clickshot" {
      Click-At ($ox + $X) ($oy + $Y); Start-Sleep -Milliseconds 700
      Shot-Window $Out
    }
    "moveshot" {
      [AU]::SetCursorPos([int]($ox + $X), [int]($oy + $Y)) | Out-Null
      Start-Sleep -Milliseconds 450
      Shot-Window $Out
    }
    "wheelshot" {
      [AU]::SetCursorPos([int]($ox + $X), [int]($oy + $Y)) | Out-Null
      Start-Sleep -Milliseconds 200
      $n = if ($Count -eq 0) { 4 } else { [Math]::Abs($Count) }
      $delta = if ($Count -lt 0) { 120 } else { -120 }
      for ($i = 0; $i -lt $n; $i++) { [AU]::mouse_event(0x0800, 0, 0, $delta, [UIntPtr]::Zero); Start-Sleep -Milliseconds 70 }
      Start-Sleep -Milliseconds 350
      Shot-Window $Out
    }
    default { throw "unknown action $Action" }
  }
} finally {
  foreach ($w in $hidden) {
    if ($w -ne $h) { [AU]::ShowWindowAsync($w, 9) | Out-Null }
  }
}

