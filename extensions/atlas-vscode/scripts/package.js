'use strict';

// Для локальной установки достаточно системного zip. Публикация в Marketplace не выполняется.
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const {execFileSync} = require('node:child_process');

const root = path.resolve(__dirname, '..');
const pkg = require('../package.json');

/** Метаданные VSIX не должны менять структуру XML при локализации описания. */
function xml(value) {
  return value.replaceAll('&', '&amp;').replaceAll('<', '&lt;').replaceAll('>', '&gt;').replaceAll('"', '&quot;');
}

/** Упаковывает только опубликованные файлы, без тестов, рабочего каталога и карт. */
function build() {
  const tmp = fs.mkdtempSync(path.join(os.tmpdir(), 'atlas-vscode-'));
  const filename = pkg.name + '-' + pkg.version + '.vsix';
  const destination = path.resolve(process.argv[2] || filename);
  try {
    for (const name of ['package.json', 'README.md', 'LICENSE', ...pkg.files]) {
      const target = path.join(tmp, 'extension', name);
      fs.mkdirSync(path.dirname(target), {recursive: true});
      fs.copyFileSync(path.join(root, name), target);
    }
    const manifest = `<?xml version="1.0" encoding="utf-8"?>
<PackageManifest Version="2.0.0" xmlns="http://schemas.microsoft.com/developer/vsx-schema/2011">
 <Metadata>
  <Identity Language="ru-RU" Id="${xml(pkg.name)}" Version="${xml(pkg.version)}" Publisher="${xml(pkg.publisher)}"/>
  <DisplayName>${xml(pkg.displayName)}</DisplayName>
  <Description xml:space="preserve">${xml(pkg.description)}</Description>
  <Categories>Visualization,Other</Categories>
  <Properties>
   <Property Id="Microsoft.VisualStudio.Code.Engine" Value="${xml(pkg.engines.vscode)}"/>
   <Property Id="Microsoft.VisualStudio.Code.ExtensionKind" Value="workspace"/>
   <Property Id="Microsoft.VisualStudio.Code.ExecutesCode" Value="true"/>
  </Properties>
  <License>extension/LICENSE</License>
 </Metadata>
 <Installation><InstallationTarget Id="Microsoft.VisualStudio.Code"/></Installation>
 <Dependencies/>
 <Assets>
  <Asset Type="Microsoft.VisualStudio.Code.Manifest" Path="extension/package.json" Addressable="true"/>
  <Asset Type="Microsoft.VisualStudio.Services.Content.Details" Path="extension/README.md" Addressable="true"/>
  <Asset Type="Microsoft.VisualStudio.Services.Content.License" Path="extension/LICENSE" Addressable="true"/>
 </Assets>
</PackageManifest>`;
    const contentTypes = {json:'application/json', js:'application/javascript', css:'text/css',
      svg:'image/svg+xml', md:'text/markdown', vsixmanifest:'text/xml'};
    const entries = Object.entries(contentTypes).map(([ext, type]) =>
      '<Default Extension="' + ext + '" ContentType="' + type + '"/>');
    const types = '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">' +
      entries.join('') + '<Override PartName="/extension/LICENSE" ContentType="text/plain"/></Types>';
    fs.writeFileSync(path.join(tmp, 'extension.vsixmanifest'), manifest);
    fs.writeFileSync(path.join(tmp, '[Content_Types].xml'), types);
    // Создание нового архива исключает оставшиеся от прежней сборки файлы.
    execFileSync('zip', ['-Xqr', 'package.zip', 'extension', 'extension.vsixmanifest', '[Content_Types].xml'], {cwd: tmp});
    fs.copyFileSync(path.join(tmp, 'package.zip'), destination);
    console.log(destination);
  } finally {
    fs.rmSync(tmp, {recursive: true, force: true});
  }
}

build();
