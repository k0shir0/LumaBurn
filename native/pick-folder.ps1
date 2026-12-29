. "$PSScriptRoot\picker-common.ps1"
$dialog = New-Object Windows.Forms.FolderBrowserDialog
$owner = New-Object Windows.Forms.Form
try {
    $owner.TopMost = $true
    $owner.ShowInTaskbar = $false
    $dialog.Description = 'Choose a folder for LumaBurn'
    $dialog.ShowNewFolderButton = $true
    $path = $null
    if ($dialog.ShowDialog($owner) -eq [Windows.Forms.DialogResult]::OK) { $path = $dialog.SelectedPath }
    [Console]::Out.WriteLine((@{ path = $path } | ConvertTo-Json -Compress))
} finally { $dialog.Dispose(); $owner.Dispose() }
