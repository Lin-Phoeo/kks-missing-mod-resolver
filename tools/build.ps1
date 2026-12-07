param([string]$Python = '.venv-build/Scripts/python.exe')
$ErrorActionPreference = 'Stop'
Set-Location -LiteralPath (Split-Path -Parent $PSScriptRoot)
& $Python -X utf8 -B -m unittest discover -s tests -q
if ($LASTEXITCODE -ne 0) { throw 'Tests failed.' }
& $Python -X utf8 -B -m PyInstaller --noconfirm --onedir --windowed --name KKS-Mod-Resolver --paths src --collect-all msgpack launch.py
if ($LASTEXITCODE -ne 0) { throw 'Build failed.' }
Copy-Item -LiteralPath README.md -Destination dist/KKS-Mod-Resolver/README.md
Copy-Item -LiteralPath THIRD_PARTY_NOTICES.md -Destination dist/KKS-Mod-Resolver/THIRD_PARTY_NOTICES.md
$docsTarget = 'dist/KKS-Mod-Resolver/docs'
New-Item -ItemType Directory -Path $docsTarget -Force | Out-Null
Get-ChildItem -LiteralPath docs -File | ForEach-Object { Copy-Item -LiteralPath $_.FullName -Destination $docsTarget -Force }
& $Python -X utf8 -B tools/collect_licenses.py dist/KKS-Mod-Resolver
if ($LASTEXITCODE -ne 0) { throw 'License collection failed.' }
