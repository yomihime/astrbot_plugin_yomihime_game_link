import {resolve, dirname, basename, relative, isAbsolute} from 'node:path';
import {tmpdir} from 'node:os';
import {fileURLToPath} from 'node:url';
import {readFile, writeFile, mkdir, readdir, lstat, realpath, mkdtemp, rm} from 'node:fs/promises';
import {createHash} from 'node:crypto';
import {mergeManifestResources} from './manifest-resources.mjs';
import {publishBuild} from './build-output.mjs';
const {build}=await import('vite').catch(error=>{
 if(error.code==='ERR_MODULE_NOT_FOUND')throw Error('Missing frontend dependencies; run npm ci --prefix pages/frontend before building',{cause:error});
 throw error;
});
const root = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const frontend = resolve(root, 'pages/frontend');
const aliasesByPath = JSON.parse(await readFile(resolve(frontend, 'src/asset-paths.json'), 'utf8'));
const assetPath = key => aliasesByPath[key] ?? key;
for (const name of Object.values(aliasesByPath)) {
  if (!/^a\/[a-z0-9_-]+\/[a-z0-9_-]+\.(js|css|svg|png)$/.test(name)) throw Error('Invalid page alias');
}
if (new Set(Object.values(aliasesByPath)).size !== Object.keys(aliasesByPath).length) throw Error('Duplicate page alias');
const invocationRoot = process.cwd();
// Vite/Rolldown may derive minifier names from cwd; all entry points use one root.
process.chdir(frontend);
const args=process.argv.slice(2);
const outputOptions=args.filter(value=>value.startsWith('--out-root='));
const bundleRoots=args.filter(value=>value.startsWith('--bundle-root=')).map(value=>value.slice('--bundle-root='.length));
if(outputOptions.length>1||args.some(value=>!value.startsWith('--out-root=')&&!value.startsWith('--bundle-root=')))throw Error('Unknown or repeated build option');
if(!bundleRoots.length)bundleRoots.push('modules');
const safeRelative=value=>typeof value==='string'&&/^[-a-zA-Z0-9_./]+$/.test(value)&&value.split('/').every(part=>part&&part!=='.'&&part!=='..');
const pageLocales = ['zh-CN','zh-TW','ja-JP','en-US'];
async function presentationCopy(source, module) {
 const copy = {}, inputs = [];
 const prefix = 'catalog.' + module.module_id + '.';
 for (const locale of pageLocales) {
  const path = resolve(source,'pages/src/i18n',locale+'.json');
  let info;
  try { info = await lstat(path); }
  catch(error) { if(error.code==='ENOENT'||error.code==='ENOTDIR')continue; throw error; }
  if (!info.isFile() || info.size > 262144 || await realpath(path) !== path) throw Error('Invalid presentation copy source');
  const messages = JSON.parse(await readFile(path,'utf8'));
  if (!Object.hasOwn(messages, prefix+'summary')) continue;
  const summary = messages[prefix+'summary'];
  const titles = Object.fromEntries((module.pages || []).map(page =>
   [page.route_id, messages[prefix+'route.'+page.route_id]]));
  const plain = (text, limit) => typeof text==='string' && text.trim() &&
   [...text].length<=limit && !/[\p{Cc}\p{Cf}\p{Cs}\u2028\u2029]/u.test(text);
  if (!plain(summary,160) || Object.values(titles).some(title=>!plain(title,256))) throw Error('Invalid presentation copy');
  copy[locale] = {summary, titles};
  inputs.push(path);
 }
 if (!inputs.length) return null;
 if (inputs.length !== pageLocales.length) throw Error('Incomplete presentation copy');
 const header = '// ygl-copy-v1 ' + JSON.stringify(copy) + '\n';
 if (Buffer.byteLength(header) > 16384) throw Error('Presentation copy exceeds byte budget');
 return {header,inputs};
}
if(bundleRoots.some(value=>!safeRelative(value)))throw Error('Invalid reviewed build root');
const outputRoot=outputOptions.length?resolve(invocationRoot,outputOptions[0].slice('--out-root='.length)):root;
const stageRoot=await mkdtemp(resolve(tmpdir(),'ygl-frontend-'));
try {
const ids=new Set();
const shell = resolve(stageRoot, 'pages/00-game-link');
const aliases = {'@game-link/ui':resolve(root,'pages/public-ui.ts'),vue: resolve(frontend, 'node_modules/vue/dist/vue.runtime.esm-bundler.js'), 'naive-ui': resolve(frontend, 'node_modules/naive-ui/es/index.mjs')};
const defines = {'process.env.NODE_ENV': JSON.stringify('production'), __VUE_OPTIONS_API__: false, __VUE_PROD_DEVTOOLS__: false, __VUE_PROD_HYDRATION_MISMATCH_DETAILS__: false};
const common = {configFile: false, root: frontend, resolve: {alias: aliases}, define: defines, logLevel: 'info'};
// The Vue public export facade can disappear from chunk.modules after folding.
// Keep its package notice alongside the rendered implementation package notices.
const runtimePackages = new Set(['vue']);
const moduleAudit = [];
const runtimeAudit = {name: 'runtime-package-notices', generateBundle(_options, bundle) {
  for (const chunk of Object.values(bundle)) if (chunk.type === 'chunk') for (const [id, meta] of Object.entries(chunk.modules)) {
    const match = /node_modules[\\/](?:(@[^\\/]+)[\\/])?([^\\/]+)/.exec(id);
    if (match) {const name = (match[1] ? match[1] + '/' : '') + match[2];
      // Preserve the Vue export facade's attribution even when production
      // folding leaves its implementation entirely in the @vue packages.
      if (meta.renderedLength === 0 && name !== 'vue') continue;
      runtimePackages.add(name); moduleAudit.push({package:name,id:id.replaceAll('\\','/').split('/node_modules/')[1],renderedLength:meta.renderedLength});}
  }
}};
await mkdir(shell, {recursive: true});
await build({...common, plugins:[runtimeAudit], build: {outDir: shell, emptyOutDir: false, lib: {entry: resolve(frontend, 'src/runtime.ts'), formats: ['es'], fileName: () => 'runtime.js'}, minify: true, sourcemap: false}});
const shellRuntimeImports = Object.fromEntries(
  ['vue', 'naive-ui', '@game-link/ui', '@game-link/core-text'].map(id => [id, './runtime.js']));
const sharedCoreText = {name: 'shared-core-text', enforce: 'pre', resolveId(id, importer) {
  if (importer && id.startsWith('.') && resolve(dirname(importer), id) === resolve(frontend, 'src/i18n/messages')) {
    return {id: '@game-link/core-text', external: true};
  }
}};
await build({...common, plugins:[runtimeAudit, sharedCoreText], build: {outDir: shell, emptyOutDir: false, lib: {entry: resolve(frontend, 'src/main.ts'), formats: ['es'], fileName: () => 'app.js', cssFileName: 'styles'}, rolldownOptions: {external: [...Object.keys(shellRuntimeImports), './module-loader.js'], output: {paths: shellRuntimeImports}}, minify: true}});
const projected=[];
const branches=[],presentationBranches=[],stylePaths=new Set(),presentationAudit=[];
for(const bundleRoot of bundleRoots)for(const packageName of (await readdir(resolve(root,bundleRoot))).sort()) {
 const source=resolve(root,bundleRoot,packageName),destination=resolve(stageRoot,bundleRoot,packageName);
 const metadata=await lstat(source);
 if(metadata.isSymbolicLink())throw Error('Reviewed source cannot be a link');
 if(!metadata.isDirectory())continue;
 if(await realpath(source)!==source)throw Error('Reviewed source changed or traverses a link');
 let manifestSource;
 try {manifestSource=await readFile(resolve(source,'yomihime.manifest.json'),'utf8');}
 catch(error){if(error.code==='ENOENT'||error.code==='ENOTDIR')continue;throw error;}
 const manifest=JSON.parse(manifestSource),entries=new Map();
 if(!/^[a-z][a-z0-9_.-]*$/.test(packageName)||manifest.package_id!==packageName||ids.has(packageName)||!Array.isArray(manifest.modules))throw Error('Invalid or duplicate reviewed package identity');
 ids.add(packageName);
 const moduleIds=new Set();
 for(const module of manifest.modules){
  if(!/^[a-z][a-z0-9_.-]*$/.test(module.module_id)||moduleIds.has(module.module_id)||!Array.isArray(module.resources))throw Error('Invalid module identity');
  moduleIds.add(module.module_id);
  const paths=new Set();
  for(const resource of module.resources){
   if(!safeRelative(resource.path)||paths.has(resource.path.toLowerCase())||!/^[0-9a-f]{64}$/.test(resource.sha256))throw Error('Invalid declared resource');
   paths.add(resource.path.toLowerCase());
  }
  for(const page of module.pages||[]){
   if(!safeRelative(page.entry)||!paths.has(page.entry.toLowerCase())||(page.styles||[]).some(style=>!safeRelative(style)||!paths.has(style.toLowerCase())))throw Error('Page must reference declared resources');
  }
 }
 for(const module of manifest.modules)for(const page of module.pages||[]) {
  const match=/^pages\/dist\/([A-Za-z0-9_-]+)\.js$/.exec(page.entry);
  if(match)entries.set(match[1],page);
 }
 // All declared owners of a shared entry must reach the same shell runtime.
 const runtimePath = entry => {
   const name = 'pages/dist/' + entry + '.js';
   const paths = new Set(manifest.modules.filter(m => m.resources.some(r => r.path === name) || entry === 'presentation-' + m.module_id)
     .map(m => assetPath('module-assets/' + packageName + '/' + m.module_id + '/' + name))
     .map(path => relative(dirname(resolve(shell, path)), resolve(shell, 'runtime.js')).replaceAll('\\', '/')));
   if (paths.size !== 1) throw Error('Ambiguous module runtime path');
   return [...paths][0];
 };
 const bundle = (entry, cssFileName, plugins=[]) =>
  build({...common, plugins, build:{outDir:resolve(destination,'pages/dist'),emptyOutDir:false,
   lib:{entry:resolve(source,'pages/src',entry+'.ts'),formats:['es'],fileName:()=>entry+'.js',cssFileName},
   rolldownOptions:{external:['vue','naive-ui','@game-link/ui'],output:{minify:true,paths:()=>runtimePath(entry)}},minify:true}});
 for(const [entry,page] of entries) {
  const styles=page.styles||[],style=styles.find(value=>/^pages\/dist\/[A-Za-z0-9_-]+\.css$/.test(value));
  await bundle(entry, style?style.split('/').at(-1).slice(0,-4):'styles');
 }
 const presentations = new Map();
 const businessEntries = new Set([...entries.keys()].map(entry =>
  resolve(source, 'pages/src', entry+'.ts').replaceAll('\\','/')));
 for (const module of manifest.modules) {
  const name = 'presentation-' + module.module_id;
  const entry = resolve(source, 'pages/src', name+'.ts');
  let sourceInfo;
  try { sourceInfo = await lstat(entry); }
  catch (error) { if (error.code === 'ENOENT' || error.code === 'ENOTDIR') continue; throw error; }
  if (!sourceInfo.isFile() || await realpath(entry) !== entry) throw Error('Invalid reviewed presentation source');
  const js = 'pages/dist/'+name+'.js', css = 'pages/dist/'+name+'.css';
  if (manifest.modules.some(candidate => (candidate.pages || []).some(page =>
   page.entry === js || page.styles?.includes(css)))) {
   throw Error('Presentation resources cannot be business page entries or styles');
  }
  const owner = manifest.package_id+'/'+module.module_id;
  const copy = await presentationCopy(source, module);
  await bundle(name, name, [{name:'module-presentation-inputs', generateBundle() {
   const files = [...this.getModuleIds()].filter(id => !id.startsWith('\0') &&
    !this.getModuleInfo(id)?.isExternal).map(id => id.split('?')[0]);
   if (files.some(id => {
    const path = relative(source,id).replaceAll('\\','/');
    return isAbsolute(path) || path === '..' || path.startsWith('../');
   })) {
    throw Error('Presentation entry depends on files outside its reviewed package');
   }
   if (files.some(id => businessEntries.has(id.replaceAll('\\','/')))) {
    throw Error('Presentation entry imports a business page entry');
   }
   presentationAudit.push({owner, entry: js,
    inputs: [...new Set([...files,...(copy?.inputs || [])].map(id => relative(root,id).replaceAll('\\','/')))].sort()});
  }}]);
  if (copy) {
   const target = resolve(destination, js);
   await writeFile(target, copy.header + await readFile(target,'utf8'));
  }
  const files = await readdir(resolve(destination,'pages/dist'));
  presentations.set(module.module_id, [js, ...(files.includes(name+'.css') ? [css] : [])]);
 }
 const generated=[];
 const generatedNames=new Set();
 for(const [entry,page] of entries){generatedNames.add(entry+'.js');for(const style of page.styles||[])if(style.startsWith('pages/dist/'))generatedNames.add(style.slice('pages/dist/'.length));}
 const presentationFiles = new Set([...presentations.values()].flat());
 for (const path of presentationFiles) generatedNames.add(path.slice('pages/dist/'.length));
 for(const file of [...generatedNames].sort()) {
  const bytes=await readFile(resolve(destination,'pages/dist',file));
  generated.push({path:'pages/dist/'+file,sha256:createHash('sha256').update(bytes).digest('hex')});
 }
 const generatedPaths = new Set(generated.map(resource => resource.path));
 for(const module of manifest.modules) {
  const ownPresentation = presentations.get(module.module_id) || [];
  module.resources = await mergeManifestResources(source, module.resources || [],
   generated.filter(resource => !presentationFiles.has(resource.path) || ownPresentation.includes(resource.path)));
 }
 await mkdir(resolve(destination,'pages'),{recursive:true});
 await writeFile(resolve(destination,'pages/resources.json'),JSON.stringify(generated,null,2)+'\n');
 await writeFile(resolve(destination,'yomihime.manifest.json'),(JSON.stringify(manifest,null,2)+'\n').replaceAll('\n',manifestSource.includes('\r\n')?'\r\n':'\n'));
 for(const module of manifest.modules) {
  const owner=manifest.package_id+'/'+module.module_id;
  for(const resource of module.resources) {
   const generatedResource=generatedPaths.has(resource.path);
   const bytes=await readFile(resolve(generatedResource?destination:source,resource.path));
   if(createHash('sha256').update(bytes).digest('hex')!==resource.sha256)throw Error('Resource hash mismatch');
   const asset=resolve(shell,assetPath('module-assets/'+owner+'/'+resource.path));await mkdir(dirname(asset),{recursive:true});await writeFile(asset,bytes);
  }
  for(const page of module.pages||[]) {
   const entry='module-assets/'+owner+'/'+page.entry;
   branches.push('case '+JSON.stringify(entry)+': return import('+JSON.stringify('./'+assetPath(entry))+');');
   for(const style of page.styles||[])stylePaths.add('module-assets/'+owner+'/'+style);
  }
  const [presentationEntry, presentationStyle] = presentations.get(module.module_id) || [];
  if (presentationEntry) {
   const entry = 'module-assets/'+owner+'/'+presentationEntry;
   presentationBranches.push('case '+JSON.stringify(entry)+': return import('+JSON.stringify('./'+assetPath(entry))+');');
   if (presentationStyle) stylePaths.add('module-assets/'+owner+'/'+presentationStyle);
  }
 }
 projected.push({package:packageName,resources:generated});
}
const loaderFunction = (name, cases, error) =>
 `export async function ${name}(entry) {\nswitch (entry) {\n${[...new Set(cases)].sort().join('\n')}\ndefault: throw new Error('${error}');\n}\n}\n`;
await writeFile(resolve(shell,'module-loader.js'),"export const sharedRuntimeUrl = new URL('./runtime.js', import.meta.url).href;\n"+
 loaderFunction('loadPage',branches,'Unknown module page')+
 loaderFunction('loadPresentation',presentationBranches,'Unknown module presentation'));
const template='<template id="module-style-assets"></template>';
let index=await readFile(resolve(frontend,'src/index.html'),'utf8');
if(index.split(template).length!==2)throw Error('Expected one inert module style template');
const styles=[...stylePaths].sort().map(path=>'<link rel="stylesheet" data-resource="'+path+'" href="./'+assetPath(path)+'">').join('');
index=index.replace(template,'<template id="module-style-assets">'+styles+'</template>').replace('<html ','<html data-page-name="00-game-link" ');
await writeFile(resolve(shell,'index.html'),index);
await mkdir(resolve(shell, 'licenses'), {recursive: true});
const notices = ['Third-party notices for the production shell and shared Vue / Naive UI runtime.\nSources are locked in pages/frontend/package-lock.json.\n'];
const licenseFiles=[];
const licenseNames=JSON.parse(await readFile(resolve(frontend,'license-paths.json'),'utf8'));
for (const name of [...runtimePackages].sort()) {
  const directory=resolve(frontend,'node_modules',name), metadata=JSON.parse(await readFile(resolve(directory,'package.json'),'utf8'));
  const files=(await readdir(directory)).filter(file=>/^(?:licen[sc]e|copying|notice)(?:\.|$)/i.test(file));
  let content=`${name} ${metadata.version}\nLicense: ${metadata.license || 'see below'}\n`;
  if (files.length) for (const file of files.sort()) content+=`\n${file}\n${await readFile(resolve(directory,file),'utf8')}\n`;
  else if (name==='css-render' || name.startsWith('@css-render/')) content+='\n'+await readFile(resolve(frontend,'legal/css-render.txt'),'utf8');
  else if (name==='vdirs') content+='\n'+await readFile(resolve(frontend,'legal/vdirs.txt'),'utf8');
  else throw Error(`Missing license text for ${name}`);
  const file=licenseNames[name] ?? name.replaceAll('/','_')+'.txt';
  if (!/^[@a-z0-9_.-]+\.txt$/.test(file) || licenseFiles.includes('licenses/'+file)) throw Error('Invalid notice path');
  await writeFile(resolve(shell,'licenses',file),content); licenseFiles.push(`licenses/${file}`); notices.push(content);
}
await writeFile(resolve(shell,'THIRD_PARTY_NOTICES.txt'),notices.join('\n\n--------------------\n\n'));
const auditDir=resolve(stageRoot,'.build/frontend'); await mkdir(auditDir,{recursive:true});
await writeFile(resolve(auditDir,'runtime-packages.json'),JSON.stringify({packages:[...runtimePackages].sort(),facades:[{package:'vue',reason:'public runtime export facade; implementation rendered from @vue packages'}],modules:moduleAudit,licenseFiles},null,2)+'\n');
await writeFile(resolve(auditDir,'presentation-entries.json'),JSON.stringify(presentationAudit,null,2)+'\n');
await publishBuild(stageRoot,outputRoot);
console.log(JSON.stringify({outputRoot,runtimeBytes:(await readFile(resolve(shell,'runtime.js'))).length,projected}));
} finally {
 if(dirname(stageRoot)!==resolve(tmpdir())||!basename(stageRoot).startsWith('ygl-frontend-'))throw Error('Invalid owned build staging directory');
 await rm(stageRoot,{recursive:true,force:true});
}
