# Use encoded flags so spaces in Windows paths remain part of a single argument.
$roots = @($env:USERPROFILE, $env:CARGO_HOME, $env:RUSTUP_HOME, $env:CARGO_TARGET_DIR, (Get-Location).Path)
$flags = foreach ($root in $roots) {
    if ($root) {
        $path = [IO.Path]::GetFullPath($root)
        "--remap-path-prefix=$path=/build"
        "--remap-path-prefix=$($path.Replace('\','/'))=/build"
    }
}
$env:CARGO_ENCODED_RUSTFLAGS = $flags -join [char]31
