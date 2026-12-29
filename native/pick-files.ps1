. "$PSScriptRoot\picker-common.ps1"
$dialog = New-Object Windows.Forms.OpenFileDialog
$owner = New-Object Windows.Forms.Form
try {
    $owner.TopMost = $true
    $owner.ShowInTaskbar = $false
    $dialog.Title = 'Choose files for LumaBurn'
    $dialog.Filter = 'All files (*.*)|*.*'
    $dialog.Multiselect = $true
    $dialog.CheckFileExists = $true
    $paths = @()
    if ($dialog.ShowDialog($owner) -eq [Windows.Forms.DialogResult]::OK) { $paths = @($dialog.FileNames) }
    [Console]::Out.WriteLine((@{ paths = $paths } | ConvertTo-Json -Compress))
} finally { $dialog.Dispose(); $owner.Dispose() }
