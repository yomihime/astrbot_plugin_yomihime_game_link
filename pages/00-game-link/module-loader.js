export const sharedRuntimeUrl = new URL('./runtime.js', import.meta.url).href;
export async function loadPage(entry) {
switch (entry) {
case "module-assets/ff14/ff14/pages/dist/entry.js": return import("./module-assets/ff14/ff14/pages/dist/entry.js");
default: throw new Error('Unknown module page');
}
}
export async function loadPresentation(entry) {
switch (entry) {
case "module-assets/ff14/ff14/pages/dist/presentation-ff14.js": return import("./module-assets/ff14/ff14/pages/dist/presentation-ff14.js");
default: throw new Error('Unknown module presentation');
}
}
