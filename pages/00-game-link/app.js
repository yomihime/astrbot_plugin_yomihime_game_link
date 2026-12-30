import { createApp as e, defineComponent as t, h as n, nextTick as r, onBeforeUnmount as i, onMounted as a, ref as o, shallowRef as s } from "./runtime.js";
import { NAlert as c, NButton as l, NCard as u } from "./runtime.js";
import { ActionBar as d, FormField as f, FormGrid as p, LogoMark as m, PageHeader as h, SettingsGroup as g, SettingsRow as _, StatusHint as v, UiProvider as y, uiText as b, uiThemeLabel as x } from "./runtime.js";
import * as S from "./module-loader.js";
import { coreText as C } from "./runtime.js";
//#region src/config-descriptors.ts
var w = (e) => typeof e == "object" && !!e && !Array.isArray(e) && [Object.prototype, null].includes(Object.getPrototypeOf(e)), T = () => {
	throw Error("operation_unavailable");
};
function E(e) {
	let t = 0, n = /* @__PURE__ */ new Set(), r = (e, i = 0) => {
		if ((++t > 4096 || i > 16) && T(), !(e === null || typeof e == "boolean" || typeof e == "number" && Number.isFinite(e))) {
			if (typeof e == "string") {
				[...e].length > 4096 && T();
				return;
			}
			(!e || typeof e != "object" || !Array.isArray(e) && !w(e) || n.has(e)) && T(), n.add(e);
			for (let [t, n] of Object.entries(e)) t.length > 128 && T(), r(n, i + 1);
			n.delete(e);
		}
	};
	r(e), new TextEncoder().encode(JSON.stringify(e)).length > 262144 && T();
}
function D(e, t = 0) {
	(!w(e) || t > 8 || ![
		"string",
		"integer",
		"number",
		"boolean",
		"object",
		"array"
	].includes(String(e.type))) && T();
	let n = e, r = ["type", "description"];
	if ("description" in n && (typeof n.description != "string" || n.description.length > 512) && T(), n.type === "object") {
		r.push("properties", "required", "additionalProperties"), (n.additionalProperties !== void 0 && n.additionalProperties !== !1 || n.properties !== void 0 && !w(n.properties)) && T();
		let e = n.properties;
		for (let [n, r] of Object.entries(e || {})) (!n || n.length > 128) && T(), D(r, t + 1);
		n.required !== void 0 && (!Array.isArray(n.required) || new Set(n.required).size !== n.required.length || n.required.some((t) => typeof t != "string" || !Object.hasOwn(e || {}, t))) && T();
	} else if (n.type === "array") r.push("items"), D(n.items, t + 1);
	else {
		r.push("enum"), n.enum !== void 0 && (!Array.isArray(n.enum) || !n.enum.length || n.enum.length > 64 || n.enum.some((e) => e !== null && ![
			"string",
			"number",
			"boolean"
		].includes(typeof e)) || new Set(n.enum.map((e) => JSON.stringify(e))).size !== n.enum.length) && T();
		let e = n.type === "string" ? ["minLength", "maxLength"] : ["integer", "number"].includes(String(n.type)) ? ["minimum", "maximum"] : [];
		r.push(...e);
		for (let t of e) t in n && (typeof n[t] != "number" || !Number.isFinite(n[t]) || n.type !== "number" && !Number.isSafeInteger(n[t]) || n.type === "string" && Number(n[t]) < 0) && T();
		e.length && e.every((e) => e in n) && Number(n[e[0]]) > Number(n[e[1]]) && T();
	}
	Object.keys(n).some((e) => !r.includes(e)) && T();
}
function O(e, t) {
	(!w(e) || Object.keys(e).some((e) => !Object.hasOwn(t, e))) && T();
	for (let t of Object.values(e)) {
		(!w(t) || !["default,description,value_schema", "choices,default,description,value_schema"].includes(Object.keys(t).sort().join()) || typeof t.description != "string" || t.description.length > 512) && T();
		let e = t;
		if (e.value_schema !== null && D(e.value_schema), Object.hasOwn(e, "choices")) {
			let t = e.choices;
			(!Array.isArray(t) || t.length > 64 || t.some((e) => !w(e) || Object.keys(e).sort().join() !== "label,value" || typeof e.label != "string" || !e.label.trim() || e.label.length > 128) || new Set(t.map((e) => JSON.stringify(e.value))).size !== t.length) && T();
		}
	}
}
//#endregion
//#region src/module-services.ts
var k = (e) => typeof e == "object" && !!e && !Array.isArray(e) && [Object.prototype, null].includes(Object.getPrototypeOf(e));
function A(e) {
	let t = JSON.parse(JSON.stringify(e)), n = (e) => (e && typeof e == "object" && (Object.values(e).forEach(n), Object.freeze(e)), e);
	return n(t);
}
var j = (e) => Number.isSafeInteger(e) && Number(e) > 0, M = () => {
	throw Error("page_unavailable");
};
function N(e) {
	let t = e;
	if ([t?.status, t?.response?.status].some((e) => e === 401 || e === 403)) return Error("admin_authorization_denied");
	let n = [
		"admin_authorization_denied",
		"page_revoked",
		"page_unavailable",
		"asset_revoked",
		"stale_context",
		"revision_conflict",
		"invalid_config",
		"secret_encryption_unavailable",
		"operation_cancelled",
		"operation_in_progress"
	];
	for (let e of [
		t?.code,
		t?.error_code,
		t?.message
	]) if (typeof e == "string" && n.includes(e)) return Error(e === "asset_revoked" ? "page_revoked" : e);
	return t?.message === "配置版本冲突，请刷新并重新核对后修改。" ? Error("revision_conflict") : Error("operation_unavailable");
}
async function P({ bridge: e, binding: t, capabilityId: n, isCurrent: r, confirmClear: i, onDispose: a }) {
	let o = Object.freeze({ ...t }), s = !1, c = !1, l = "", u = 0, d = null, f = (t) => {
		t && Promise.resolve().then(() => e.apiPost("admin/module-page-session-close", { page_session: t })).catch(() => {});
	};
	a(() => {
		c = !0, f(l), l = "", u = 0;
	});
	let p = (e = !1) => {
		if (!r()) throw Error(e ? "page_revoked" : "page_unavailable");
	};
	async function m() {
		if (p(), c) throw Error("page_revoked");
		return l && performance.now() < u - 1e4 ? l : (d ||= (async () => {
			let t = performance.now(), n = t < u ? l : "", i;
			try {
				i = await e.apiPost("admin/module-page-session", {
					...o,
					relative_expiry: !0,
					...n ? { previous_session: n } : {}
				});
			} catch (e) {
				throw N(e);
			}
			if (!k(i) || Object.keys(i).sort().join() !== "expires_in,page_session" || typeof i.page_session != "string" || !i.page_session || i.page_session.length > 512 || typeof i.expires_in != "number" || !Number.isFinite(i.expires_in) || i.expires_in <= 0 || i.expires_in > 30) throw Error("operation_unavailable");
			if (c || !r()) throw f(i.page_session), Error("page_revoked");
			let a = t + i.expires_in * 1e3;
			if (performance.now() >= a) throw f(i.page_session), Error("operation_unavailable");
			return l = i.page_session, u = a, l;
		})().finally(() => {
			d = null;
		}), d);
	}
	await m();
	async function h(t, n = {}) {
		p();
		let r = await m();
		p(!0);
		let i;
		try {
			i = await e.apiPost("admin/module-" + t, {
				...n,
				...o,
				page_session: r
			});
		} catch (e) {
			throw p(!0), N(e);
		}
		return p(!0), i;
	}
	async function g(e, t, n) {
		if (p(), s) throw Error("operation_in_progress");
		if (!j(t)) throw Error("invalid_config");
		s = !0;
		try {
			let r = await h(e, {
				...n,
				expected_revision: t
			});
			if (!k(r) || Object.keys(r).join() !== "revision" || !j(r.revision) || Number(r.revision) <= t) throw Error("operation_unavailable");
			return A(r);
		} finally {
			s = !1;
		}
	}
	return Object.freeze({
		jobs: Object.freeze({
			submit(e) {
				return h("job-submit", { request: e });
			},
			status(e) {
				return h("job-status", { job_id: e });
			},
			result(e, t = {}) {
				return h("job-result", {
					job_id: e,
					...t
				});
			},
			cancel(e, t) {
				return j(t) ? h("job-cancel", {
					job_id: e,
					expected_revision: t
				}) : Promise.reject(Error("invalid_config"));
			},
			retry(e, t) {
				return j(t) ? h("job-retry", {
					job_id: e,
					expected_revision: t
				}) : Promise.reject(Error("invalid_config"));
			},
			async resource(e, t) {
				let n = await h("job-resource", {
					job_id: e,
					asset_id: t
				});
				if (!k(n) || n.media_type !== "image/png" || typeof n.base64 != "string" || n.base64.length > 5592416) throw Error("operation_unavailable");
				let r = atob(n.base64), i = Uint8Array.from(r, (e) => e.charCodeAt(0));
				return p(!0), new Blob([i], { type: n.media_type });
			}
		}),
		async invoke(e, t) {
			return p(), (e !== n || !e) && M(), h("invoke", {
				capability_id: e,
				parameters: t
			});
		},
		async preview(e, t) {
			return p(), (e !== n || !e) && M(), h("preview", {
				capability_id: e,
				parameters: t
			});
		},
		config: Object.freeze({
			async current() {
				let e = await h("config-current");
				if (E(e), !k(e) || !j(e.revision) || !k(e.fields) || !["fields,revision", "descriptors,fields,revision"].includes(Object.keys(e).sort().join())) throw Error("operation_unavailable");
				for (let t of Object.values(e.fields)) if (!k(t) || Object.keys(t).sort().join() !== (t.source === "legacy" ? "migration_pending,present,source,state,value" : "present,source,state,value") || !["valid", "invalid"].includes(String(t.state)) || typeof t.present != "boolean" || ![
					"sqlite",
					"default",
					"legacy"
				].includes(String(t.source)) || t.source === "legacy" && (t.migration_pending !== !0 || t.present !== !1 || t.state !== "valid")) throw Error("operation_unavailable");
				return Object.hasOwn(e, "descriptors") && O(e.descriptors, e.fields), A(e);
			},
			save(e, t) {
				return !k(t) || !Object.keys(t).length ? Promise.reject(Error("invalid_config")) : g("config-save", e, { values: t });
			},
			clear(e, t) {
				return !Array.isArray(t) || !t.length || !t.every((e) => typeof e == "string" && e.length > 0) || new Set(t).size !== t.length ? Promise.reject(Error("invalid_config")) : g("config-clear", e, { fields: t });
			}
		}),
		credentials: Object.freeze({
			async status() {
				let e = await h("credential-status");
				if (!k(e) || !j(e.revision) || !k(e.fields) || Object.keys(e).sort().join() !== "fields,revision") throw Error("operation_unavailable");
				for (let t of Object.values(e.fields)) if (!k(t) || Object.keys(t).sort().join() !== "configured,decryptable,upstream" || typeof t.configured != "boolean" || typeof t.decryptable != "boolean" || t.upstream !== "unverified") throw Error("operation_unavailable");
				return A(e);
			},
			replace(e, t, n) {
				return typeof t != "string" || !t || !k(n) || ![
					"client_id,client_secret",
					"token",
					"subject,token"
				].includes(Object.keys(n).sort().join()) || Object.values(n).some((e) => typeof e != "string" || !e.length || e.length > ("token" in n ? 4096 : 512) || /[\x00-\x1f\x7f-\x9f]/u.test(e)) ? Promise.reject(Error("invalid_config")) : g("credential-replace", e, {
					field: t,
					pair: { ...n }
				});
			},
			async authorize(e, t, n, r = "") {
				if (p(), s) throw Error("operation_in_progress");
				if (!j(e) || typeof t != "string" || !t || t.length > 64 || ![
					"begin",
					"poll",
					"cancel",
					"qr",
					"revoke"
				].includes(n) || typeof r != "string" || r.length > 256) throw Error("invalid_config");
				s = !0;
				try {
					let i = await h("credential-authorize", {
						expected_revision: e,
						flow_id: t,
						step: n,
						session_id: r
					});
					if (!k(i)) throw Error("operation_unavailable");
					return A(i);
				} finally {
					s = !1;
				}
			},
			async clear(e, t) {
				if (p(), s) throw Error("operation_in_progress");
				if (!j(e) || typeof t != "string" || !t) throw Error("invalid_config");
				s = !0;
				let n = !1;
				try {
					n = await i(t, e, r), p();
				} finally {
					s = !1;
				}
				if (!n) throw Error("operation_cancelled");
				return g("credential-clear", e, {
					field: t,
					confirmation: "CLEAR MODULE CREDENTIAL"
				});
			}
		})
	});
}
//#endregion
//#region src/catalog.ts
var F = (e) => typeof e == "object" && !!e && !Array.isArray(e), I = (e, t = 4096) => typeof e == "string" && e.length > 0 && e.length <= t;
function L(e) {
	if (!I(e)) return !1;
	let t = /^module-assets\/[a-z][a-z0-9_.-]*\/[a-z][a-z0-9_.-]*\/(.+)$/.exec(e);
	return !t || t[1].length > 240 || !/\.(?:js|css|svg|png|jpg|jpeg|webp|woff|woff2)$/.test(t[1]) ? !1 : t[1].split("/").every((e) => /^[A-Za-z0-9_-][A-Za-z0-9_.-]*$/.test(e) && !e.endsWith(".") && !/^(?:CON|PRN|AUX|NUL|COM[1-9]|LPT[1-9])(?:\.|$)/i.test(e));
}
var R = (e) => L(e) && /^module-assets\/[a-z][a-z0-9_.-]*\/[a-z][a-z0-9_.-]*\/pages\//.test(e);
function z(e, t, n) {
	if (e == null) return null;
	let r = (e, t) => typeof e == "string" && e.trim().length > 0 && [...e].length <= t && !/[\p{Cc}\p{Cf}\p{Cs}]/u.test(e), i = () => {
		throw Error("invalid_catalog");
	};
	(!F(e) || Object.keys(e).some((e) => ![
		"default_name",
		"localized_names",
		"short_name",
		"logo_resource",
		"summary"
	].includes(e)) || !r(e.default_name, 128)) && i();
	let a = e, o = Object.hasOwn(a, "localized_names") ? a.localized_names : {}, s = a.short_name ?? null;
	(!F(o) || Object.keys(o).length > 16 || s !== null && !r(s, 32)) && i();
	let c = a.summary ?? null;
	c !== null && !r(c, 160) && i();
	let l = o, u = /* @__PURE__ */ new Set();
	for (let [e, t] of Object.entries(l)) {
		let n = e.toLowerCase(), a = n.split("-");
		(!/^[a-z]{2,8}(?:-[a-z]{4})?(?:-(?:[a-z]{2}|[0-9]{3}))?(?:-(?:[a-z0-9]{5,8}|[0-9][a-z0-9]{3})){0,4}$/i.test(e) || u.has(n) || new Set(a).size !== a.length || !r(t, 128)) && i(), u.add(n);
	}
	let d = a.logo_resource === "" ? null : a.logo_resource ?? null;
	return d !== null && (!L(d) || !d.startsWith(t) || !/\.(?:svg|png|jpg|jpeg)$/.test(d) || !n.some((e) => e.path === d)) && i(), {
		summary: c,
		logo_resource: d,
		default_name: a.default_name,
		localized_names: { ...l },
		short_name: s
	};
}
function B(e, t, n = !1) {
	let r = e.display;
	if (!r) return e.module_id;
	if (n && r.short_name) return r.short_name;
	let i = t.toLowerCase(), a = Object.entries(r.localized_names);
	return a.find(([e]) => e.toLowerCase() === i)?.[1] ?? a.find(([e]) => e.toLowerCase() === i.split("-")[0])?.[1] ?? r.default_name ?? e.module_id;
}
function V(e, t, n = !1) {
	let r = e.map((e) => B(e, t, n));
	return new Map(e.map((e, t) => [e.module_id, r.filter((e) => e.normalize("NFC").toLowerCase() === r[t].normalize("NFC").toLowerCase()).length > 1 ? r[t] + " · " + e.module_id : r[t]]));
}
function ee(e) {
	let t = () => {
		throw Error("invalid_catalog");
	};
	(!F(e) || e.schema_version !== 1 || !F(e.runtime) || ![
		"ready",
		"not_ready",
		"invalid_config",
		"closing",
		"closed"
	].includes(String(e.runtime.state)) || new TextEncoder().encode(JSON.stringify(e)).length > 262144) && t();
	let n = e;
	if (n.modules === null) return (n.catalog_revision !== null || !["not_ready", "invalid_config"].includes(n.runtime.state)) && t(), {
		schema_version: 1,
		catalog_revision: null,
		runtime: { state: n.runtime.state },
		modules: null
	};
	(!Number.isSafeInteger(n.catalog_revision) || n.catalog_revision < 0 || !Array.isArray(n.modules) || n.modules.length > 64) && t();
	let r = n.legacy_config_policies ?? [];
	(!Array.isArray(r) || r.length > 64 || r.some((e) => !F(e) || Object.keys(e).sort().join() !== "policy_id,target_owner" || !I(e.policy_id, 128) || !/^[a-z][a-z0-9_.-]*$/.test(e.policy_id) || !I(e.target_owner) || !n.modules.some((t) => t.module_id === e.target_owner)) || new Set(r.map((e) => e.policy_id)).size !== r.length) && t();
	let i = n.modules.map((e) => {
		(!F(e) || !I(e.module_id) || !/^[a-z][a-z0-9_.-]*\/[a-z][a-z0-9_.-]*$/.test(e.module_id) || !I(e.route) || ![
			"loaded",
			"disabled",
			"unavailable"
		].includes(String(e.state)) || !Number.isSafeInteger(e.module_epoch) || Number(e.module_epoch) < 0 || !Array.isArray(e.pages) || e.pages.length > 64 || !Array.isArray(e.resources) || e.resources.length > 128) && t();
		let r = e, i = r.module_id.split("/")[0], a = r.source ?? {
			kind: "unknown",
			package_id: i
		};
		(!F(a) || Object.keys(a).some((e) => ![
			"kind",
			"package_id",
			"display_name",
			"module_order"
		].includes(e)) || typeof a.kind != "string" || ![
			"builtin",
			"extension",
			"unknown"
		].includes(a.kind) || a.package_id !== i) && t();
		let o = a.module_order ?? [];
		(!Array.isArray(o) || o.length > 64 || o.some((e) => typeof e != "string" || e.length > 4096 || !/^[a-z][a-z0-9_.-]*$/.test(e)) || new Set(o).size !== o.length) && t();
		let s = a.display_name ?? null;
		s !== null && (typeof s != "string" || [...s].length > 128 || /[\p{Cc}\p{Cf}\p{Cs}]/u.test(s)) && t();
		let c = typeof s == "string" && s.trim() ? s : null;
		(r.state === "loaded" ? !I(r.runtime_id) || r.enabled !== !0 || r.lifecycle !== "active" || n.runtime.state !== "ready" : r.runtime_id !== null || r.pages.length || r.resources.length) && t(), (!I(r.asset_version, 64) || !/^[a-f0-9]{64}$/.test(r.asset_version)) && t();
		let l = `module-assets/${r.module_id}/`, u = r.resources.map((e) => ((!F(e) || !L(e.path) || !e.path.startsWith(l) || !I(e.sha256, 64) || !/^[a-f0-9]{64}$/.test(e.sha256)) && t(), {
			path: e.path,
			sha256: e.sha256
		}));
		new Set(u.map((e) => e.path)).size !== u.length && t();
		let d = r.pages.map((e) => ((!F(e) || !I(e.route_id, 128) || !/^[a-z][a-z0-9_.-]*$/.test(e.route_id) || !I(e.title, 256) || !(e.role === void 0 || [
			"home",
			"config",
			"aux"
		].includes(String(e.role))) || !Number.isSafeInteger(e.order) || e.access !== "public_web" || !(e.capability_id === null || I(e.capability_id, 128)) || !R(e.entry) || !e.entry.startsWith(l) || !e.entry.endsWith(".js") || !Array.isArray(e.styles) || e.styles.length > 16 || !e.styles.every((e) => R(e) && e.startsWith(l) && e.endsWith(".css"))) && t(), [e.entry, ...e.styles].every((e) => u.some((t) => t.path === e)) || t(), {
			role: e.role ?? "aux",
			route_id: e.route_id,
			title: e.title,
			order: e.order,
			access: "public_web",
			capability_id: e.capability_id,
			entry: e.entry,
			styles: [...e.styles]
		}));
		return (new Set(d.map((e) => e.route_id)).size !== d.length || ["home", "config"].some((e) => d.filter((t) => t.role === e).length > 1)) && t(), {
			source: {
				module_order: [...o],
				display_name: c,
				kind: a.kind,
				package_id: i
			},
			display: z(r.display, l, u),
			module_id: r.module_id,
			route: r.route,
			state: r.state,
			module_epoch: r.module_epoch,
			runtime_id: r.runtime_id,
			asset_version: r.asset_version,
			pages: d.sort((e, t) => e.order - t.order || e.route_id.localeCompare(t.route_id)),
			resources: u
		};
	});
	return new Set(i.map((e) => e.module_id)).size !== i.length && t(), {
		legacy_config_policies: r.map((e) => ({
			policy_id: e.policy_id,
			target_owner: e.target_owner
		})),
		schema_version: 1,
		catalog_revision: n.catalog_revision,
		runtime: { state: n.runtime.state },
		modules: i
	};
}
function te(e, t) {
	return `#/module/${encodeURIComponent(e)}/${encodeURIComponent(t)}`;
}
function ne(e) {
	let t = /^#\/module\/([^/]+)\/([^/]+)$/.exec(e);
	if (!t) return null;
	try {
		return {
			owner: decodeURIComponent(t[1]),
			route: decodeURIComponent(t[2])
		};
	} catch {
		return null;
	}
}
function H(e, t = "zh-CN") {
	let n = /* @__PURE__ */ new Map(), r = (e, n) => B(e, t).localeCompare(B(n, t), t) || e.module_id.localeCompare(n.module_id, "en");
	for (let t of e) {
		let e = t.module_id.split("/")[0], r = n.get(e) || [];
		r.push(t), n.set(e, r);
	}
	let i = /* @__PURE__ */ new Map();
	for (let [e, a] of [...n].sort(([e], [t]) => e < t ? -1 : +(e > t))) {
		let n = new Set(a.map((e) => e.source?.kind || "unknown")), o = n.size === 1 ? [...n][0] : "unknown", s = o === "builtin" ? "builtin" : "package:" + e, c = new Set(a.map((e) => e.source?.display_name || null)), l = c.size === 1 ? [...c][0] : null, u = new Set(a.map((e) => JSON.stringify(e.source?.module_order || []))), d = o === "extension" && u.size === 1 ? JSON.parse([...u][0]) : [], f = (e) => {
			let t = d.indexOf(e.module_id.split("/")[1]);
			return t < 0 ? 2 ** 53 - 1 : t;
		}, p = i.get(s) || {
			key: s,
			title: o === "builtin" ? C(t, "shell.builtin") : o === "extension" ? l || e : C(t, "shell.unknownSource", { name: e }),
			modules: []
		};
		p.modules.push(...[...a].sort((e, t) => f(e) - f(t) || r(e, t))), i.set(s, p);
	}
	let a = i.get("builtin");
	return a && a.modules.sort(r), [...i.values()].sort((e, t) => e.key === "builtin" ? -1 : t.key === "builtin" ? 1 : e.key < t.key ? -1 : 1);
}
//#endregion
//#region src/lifecycle.ts
function U(e) {
	let t = new AbortController(), n = /* @__PURE__ */ new Set(), r = !1;
	return Object.freeze({
		signal: t.signal,
		isCurrent: () => !r && e(),
		onDispose(e) {
			if (r) {
				try {
					e();
				} catch (t) {
					throw n.add(e), t;
				}
				return () => {
					n.delete(e);
				};
			}
			return n.add(e), () => {
				n.delete(e);
			};
		},
		dispose() {
			if (r && !n.size) return;
			r = !0, t.abort();
			let e = [];
			for (let t of n) try {
				t(), n.delete(t);
			} catch (t) {
				e.push(t);
			}
			if (e.length) throw AggregateError(e, "cleanup_pending");
		}
	});
}
var W = /* @__PURE__ */ new Set([
	"isDark",
	"theme",
	"locale",
	"i18n",
	"displayName",
	"pageTitle"
]);
function re(e) {
	let t = /* @__PURE__ */ new Set(), n = (e) => {
		if (e === null || typeof e == "string" || typeof e == "boolean" || typeof e == "number" && Number.isFinite(e) && !Object.is(e, -0)) return e;
		if (!e || typeof e != "object" || t.has(e)) throw Error("invalid_context");
		if (Array.isArray(e)) {
			if (Object.keys(e).length !== e.length || Object.keys(e).some((e, t) => e !== String(t))) throw Error("invalid_context");
		} else if (![Object.prototype, null].includes(Object.getPrototypeOf(e))) throw Error("invalid_context");
		t.add(e);
		let r = Array.isArray(e) ? e.map(n) : Object.fromEntries(Object.keys(e).sort().map((t) => [t, n(e[t])]));
		return t.delete(e), r;
	};
	if (!e || typeof e != "object" || Array.isArray(e) || ![Object.prototype, null].includes(Object.getPrototypeOf(e))) throw Error("invalid_context");
	return JSON.stringify(n(Object.fromEntries(Object.entries(e).filter(([e]) => !W.has(e)))));
}
function G(e, t, n) {
	return JSON.stringify([
		e.module_id,
		e.module_epoch,
		e.runtime_id,
		e.asset_version,
		t.route_id,
		t.entry,
		t.styles,
		t.capability_id,
		n
	]);
}
//#endregion
//#region node_modules/@noble/hashes/utils.js
function ie(e) {
	return e instanceof Uint8Array || ArrayBuffer.isView(e) && e.constructor.name === "Uint8Array";
}
function K(e, t, n = "") {
	let r = ie(e), i = e?.length, a = t !== void 0;
	if (!r || a && i !== t) {
		let o = n && `"${n}" `, s = a ? ` of length ${t}` : "", c = r ? `length=${i}` : `type=${typeof e}`;
		throw Error(o + "expected Uint8Array" + s + ", got " + c);
	}
	return e;
}
function q(e, t = !0) {
	if (e.destroyed) throw Error("Hash instance has been destroyed");
	if (t && e.finished) throw Error("Hash#digest() has already been called");
}
function ae(e, t) {
	K(e, void 0, "digestInto() output");
	let n = t.outputLen;
	if (e.length < n) throw Error("\"digestInto() output\" expected to be of length >=" + n);
}
function J(...e) {
	for (let t = 0; t < e.length; t++) e[t].fill(0);
}
function Y(e) {
	return new DataView(e.buffer, e.byteOffset, e.byteLength);
}
function X(e, t) {
	return e << 32 - t | e >>> t;
}
function Z(e, t = {}) {
	let n = (t, n) => e(n).update(t).digest(), r = e(void 0);
	return n.outputLen = r.outputLen, n.blockLen = r.blockLen, n.create = (t) => e(t), Object.assign(n, t), Object.freeze(n);
}
var Q = (e) => ({ oid: Uint8Array.from([
	6,
	9,
	96,
	134,
	72,
	1,
	101,
	3,
	4,
	2,
	e
]) });
//#endregion
//#region node_modules/@noble/hashes/_md.js
function oe(e, t, n) {
	return e & t ^ ~e & n;
}
function se(e, t, n) {
	return e & t ^ e & n ^ t & n;
}
var ce = class {
	blockLen;
	outputLen;
	padOffset;
	isLE;
	buffer;
	view;
	finished = !1;
	length = 0;
	pos = 0;
	destroyed = !1;
	constructor(e, t, n, r) {
		this.blockLen = e, this.outputLen = t, this.padOffset = n, this.isLE = r, this.buffer = new Uint8Array(e), this.view = Y(this.buffer);
	}
	update(e) {
		q(this), K(e);
		let { view: t, buffer: n, blockLen: r } = this, i = e.length;
		for (let a = 0; a < i;) {
			let o = Math.min(r - this.pos, i - a);
			if (o === r) {
				let t = Y(e);
				for (; r <= i - a; a += r) this.process(t, a);
				continue;
			}
			n.set(e.subarray(a, a + o), this.pos), this.pos += o, a += o, this.pos === r && (this.process(t, 0), this.pos = 0);
		}
		return this.length += e.length, this.roundClean(), this;
	}
	digestInto(e) {
		q(this), ae(e, this), this.finished = !0;
		let { buffer: t, view: n, blockLen: r, isLE: i } = this, { pos: a } = this;
		t[a++] = 128, J(this.buffer.subarray(a)), this.padOffset > r - a && (this.process(n, 0), a = 0);
		for (let e = a; e < r; e++) t[e] = 0;
		n.setBigUint64(r - 8, BigInt(this.length * 8), i), this.process(n, 0);
		let o = Y(e), s = this.outputLen;
		if (s % 4) throw Error("_sha2: outputLen must be aligned to 32bit");
		let c = s / 4, l = this.get();
		if (c > l.length) throw Error("_sha2: outputLen bigger than state");
		for (let e = 0; e < c; e++) o.setUint32(4 * e, l[e], i);
	}
	digest() {
		let { buffer: e, outputLen: t } = this;
		this.digestInto(e);
		let n = e.slice(0, t);
		return this.destroy(), n;
	}
	_cloneInto(e) {
		e ||= new this.constructor(), e.set(...this.get());
		let { blockLen: t, buffer: n, length: r, finished: i, destroyed: a, pos: o } = this;
		return e.destroyed = a, e.finished = i, e.length = r, e.pos = o, r % t && e.buffer.set(n), e;
	}
	clone() {
		return this._cloneInto();
	}
}, le = /* @__PURE__ */ Uint32Array.from([
	1779033703,
	3144134277,
	1013904242,
	2773480762,
	1359893119,
	2600822924,
	528734635,
	1541459225
]), ue = /* @__PURE__ */ Uint32Array.from([
	1116352408,
	1899447441,
	3049323471,
	3921009573,
	961987163,
	1508970993,
	2453635748,
	2870763221,
	3624381080,
	310598401,
	607225278,
	1426881987,
	1925078388,
	2162078206,
	2614888103,
	3248222580,
	3835390401,
	4022224774,
	264347078,
	604807628,
	770255983,
	1249150122,
	1555081692,
	1996064986,
	2554220882,
	2821834349,
	2952996808,
	3210313671,
	3336571891,
	3584528711,
	113926993,
	338241895,
	666307205,
	773529912,
	1294757372,
	1396182291,
	1695183700,
	1986661051,
	2177026350,
	2456956037,
	2730485921,
	2820302411,
	3259730800,
	3345764771,
	3516065817,
	3600352804,
	4094571909,
	275423344,
	430227734,
	506948616,
	659060556,
	883997877,
	958139571,
	1322822218,
	1537002063,
	1747873779,
	1955562222,
	2024104815,
	2227730452,
	2361852424,
	2428436474,
	2756734187,
	3204031479,
	3329325298
]), de = /* @__PURE__ */ new Uint32Array(64), fe = class extends ce {
	constructor(e) {
		super(64, e, 8, !1);
	}
	get() {
		let { A: e, B: t, C: n, D: r, E: i, F: a, G: o, H: s } = this;
		return [
			e,
			t,
			n,
			r,
			i,
			a,
			o,
			s
		];
	}
	set(e, t, n, r, i, a, o, s) {
		this.A = e | 0, this.B = t | 0, this.C = n | 0, this.D = r | 0, this.E = i | 0, this.F = a | 0, this.G = o | 0, this.H = s | 0;
	}
	process(e, t) {
		for (let n = 0; n < 16; n++, t += 4) de[n] = e.getUint32(t, !1);
		for (let e = 16; e < 64; e++) {
			let t = de[e - 15], n = de[e - 2], r = X(t, 7) ^ X(t, 18) ^ t >>> 3, i = X(n, 17) ^ X(n, 19) ^ n >>> 10;
			de[e] = i + de[e - 7] + r + de[e - 16] | 0;
		}
		let { A: n, B: r, C: i, D: a, E: o, F: s, G: c, H: l } = this;
		for (let e = 0; e < 64; e++) {
			let t = X(o, 6) ^ X(o, 11) ^ X(o, 25), u = l + t + oe(o, s, c) + ue[e] + de[e] | 0, d = (X(n, 2) ^ X(n, 13) ^ X(n, 22)) + se(n, r, i) | 0;
			l = c, c = s, s = o, o = a + u | 0, a = i, i = r, r = n, n = u + d | 0;
		}
		n = n + this.A | 0, r = r + this.B | 0, i = i + this.C | 0, a = a + this.D | 0, o = o + this.E | 0, s = s + this.F | 0, c = c + this.G | 0, l = l + this.H | 0, this.set(n, r, i, a, o, s, c, l);
	}
	roundClean() {
		J(de);
	}
	destroy() {
		this.set(0, 0, 0, 0, 0, 0, 0, 0), J(this.buffer);
	}
}, pe = class extends fe {
	A = le[0] | 0;
	B = le[1] | 0;
	C = le[2] | 0;
	D = le[3] | 0;
	E = le[4] | 0;
	F = le[5] | 0;
	G = le[6] | 0;
	H = le[7] | 0;
	constructor() {
		super(32);
	}
}, me = /* @__PURE__ */ Z(() => new pe(), /* @__PURE__ */ Q(1));
//#endregion
//#region src/sha256.ts
async function he(e) {
	try {
		let t = globalThis.crypto?.subtle, n = t && typeof t.digest == "function" ? new Uint8Array(await t.digest("SHA-256", e)) : me(e);
		return Array.from(n, (e) => e.toString(16).padStart(2, "0")).join("");
	} catch {
		throw Error("asset_digest_unavailable");
	}
}
//#endregion
//#region src/i18n/locale.ts
var ge = [
	"zh-CN",
	"zh-TW",
	"ja-JP",
	"en-US"
], _e = "zh-CN";
function ve(e) {
	if (typeof e != "string" || e.length > 64) return null;
	try {
		let { language: t, script: n, region: r } = new Intl.Locale(e.trim().replaceAll("_", "-"));
		switch (t) {
			case "en": return "en-US";
			case "ja": return "ja-JP";
			case "zh": return n === "Hant" || !n && [
				"TW",
				"HK",
				"MO"
			].includes(r ?? "") ? "zh-TW" : "zh-CN";
			default: return null;
		}
	} catch {
		return null;
	}
}
function ye(e) {
	return ge.find((t) => t === e) ?? "auto";
}
function be(e, t) {
	return e === "auto" ? ve(t) ?? "zh-CN" : e;
}
function xe(e, t, n) {
	let r = Object.hasOwn(e, t) ? e[t] : void 0, i = r && Object.hasOwn(r, n) ? r[n] : void 0;
	return typeof i == "string" ? i : void 0;
}
var Se = /\{([a-zA-Z][a-zA-Z0-9_]*)\}/g;
function Ce(e) {
	return [...e.matchAll(Se)].map((e) => e[1]).sort().join(",");
}
function we(e, t, n) {
	let r = ve(t) ?? "zh-CN", i = xe(e, _e, n), a = xe(e, r, n);
	return a === void 0 ? i : i === void 0 || a === i || Ce(a) === Ce(i) ? a : i;
}
var Te = 16384, Ee = "catalog.summary", De = (e) => "catalog.route." + e;
function Oe(e) {
	return typeof e == "object" && !!e && !Array.isArray(e);
}
function ke(e, t) {
	return typeof e == "string" && !!e.trim() && [...e].length <= t && !/[\p{Cc}\p{Cf}\p{Cs}\p{Zl}\p{Zp}]/u.test(e);
}
function Ae(e, t) {
	let n = e.subarray(0, 16385), r = n.indexOf(10), i = r === -1 ? e.length : r;
	if (i > Te) return null;
	try {
		let e = new TextDecoder("utf-8", {
			fatal: !0,
			ignoreBOM: !0
		}).decode(n.subarray(0, i));
		if (!e.startsWith("// ygl-copy-v1 ")) return null;
		let r = JSON.parse(e.slice(15));
		if (!Oe(r)) return null;
		let a = {};
		for (let [e, n] of Object.entries(r)) {
			let r = ge.find((t) => t === e);
			if (!r || !Oe(n) || Object.keys(n).some((e) => e !== "summary" && e !== "titles")) return null;
			let i = n.summary;
			if (i !== void 0 && !ke(i, 160)) return null;
			let o = {};
			if (i !== void 0 && (o[Ee] = i), n.titles !== void 0) {
				if (!Oe(n.titles)) return null;
				for (let [e, r] of Object.entries(n.titles)) {
					if (!t.has(e) || !ke(r, 256)) return null;
					o[De(e)] = r;
				}
			}
			if (!Object.keys(o).length) return null;
			a[r] = o;
		}
		return Object.keys(a).length ? a : null;
	} catch {
		return null;
	}
}
//#endregion
//#region src/ui/page-appearance.ts
var je = {
	background: "--ui-background",
	panel: "--ui-panel",
	text: "--ui-text",
	muted: "--ui-muted",
	border: "--ui-border",
	accent: "--ui-accent",
	accentContrast: "--ui-accent-contrast",
	logo: "--ui-logo"
}, Me = {
	light: {
		background: "#f7f4ed",
		panel: "#efebe4",
		text: "#302c30",
		muted: "#787078",
		border: "#d9d2cb",
		accent: "#655071",
		accentContrast: "#ffffff",
		logo: "#a99866"
	},
	dark: {
		background: "#211e26",
		panel: "#2a2630",
		text: "#eae6df",
		muted: "#aaa1ab",
		border: "#49414e",
		accent: "#c4ad78",
		accentContrast: "#211e26",
		logo: "#c4ad78"
	}
}, Ne = {
	light: {
		hover: "#796087",
		pressed: "#503d5c"
	},
	dark: {
		hover: "#d7c497",
		pressed: "#ae9460"
	}
};
function Pe(e) {
	if (!e || typeof e != "object" || Array.isArray(e)) return null;
	let t = Object.getPrototypeOf(e);
	if (t !== Object.prototype && t !== null) return null;
	let n = Reflect.ownKeys(e), r = Object.getOwnPropertyDescriptors(e);
	return n.some((e) => !Object.hasOwn(r[e], "value") || !r[e].enumerable) ? null : n.map((t) => [t, Reflect.get(e, t)]);
}
function Fe(e) {
	try {
		return Pe(e)?.every(([e, t]) => (e === "light" || e === "dark") && Pe(t)?.every(([e, t]) => Object.hasOwn(je, e) && typeof t == "string" && t.length === 7 && /^#[\da-f]{6}$/i.test(t))) ?? !1;
	} catch {
		return !1;
	}
}
function Ie(e, t) {
	let n = Fe(t) && Object.hasOwn(t, e) ? t[e] : void 0, r = Object.freeze({
		...Me[e],
		...n
	}), { background: i, panel: a, text: o, muted: s, border: c, accent: l, accentContrast: u } = r, d = n && Object.hasOwn(n, "accent"), f = Object.freeze(Object.fromEntries(Object.keys(je).map((e) => [je[e], r[e]]))), p = Object.freeze({
		common: Object.freeze({
			heightMedium: "40px",
			borderRadius: "2px",
			bodyColor: i,
			cardColor: a,
			textColorBase: o,
			textColor1: o,
			textColor2: o,
			textColor3: s,
			placeholderColor: s,
			borderColor: c,
			dividerColor: c,
			primaryColor: l,
			primaryColorSuppl: l,
			primaryColorHover: d ? l : Ne[e].hover,
			primaryColorPressed: d ? l : Ne[e].pressed
		}),
		Button: Object.freeze({
			textColorPrimary: u,
			textColorHoverPrimary: u,
			textColorPressedPrimary: u,
			textColorFocusPrimary: u
		})
	});
	return Object.freeze({
		theme: e,
		colors: r,
		cssVars: f,
		naiveOverrides: p
	});
}
//#endregion
//#region src/asset-paths.json
var Le = {
	"module-assets/ff14/ff14/assets/ff14-meteor.png": "a/ff14/logo.png",
	"module-assets/ff14/ff14/assets/ff14-meteor.svg": "a/ff14/logo.svg",
	"module-assets/ff14/ff14/pages/dist/entry.js": "a/ff14/entry.js",
	"module-assets/ff14/ff14/pages/dist/styles.css": "a/ff14/view.css",
	"module-assets/ff14/ff14/pages/dist/presentation-ff14.js": "a/ff14/theme.js",
	"module-assets/ff14/ff14/pages/dist/presentation-ff14.css": "a/ff14/theme.css"
};
//#endregion
//#region src/module-assets.ts
function Re(e) {
	return Object.hasOwn(Le, e) ? Le[e] : e;
}
function ze(e, t) {
	return JSON.stringify([
		e.module_id,
		e.runtime_id,
		e.module_epoch,
		e.asset_version,
		t,
		e.resources,
		e.pages.map((e) => [
			e.route_id,
			e.entry,
			e.styles,
			e.capability_id
		])
	]);
}
function Be(e) {
	if (e.state !== "loaded" || !e.runtime_id || !/^[a-z][a-z0-9_.-]*\/[a-z][a-z0-9_.-]*$/.test(e.module_id)) return null;
	let t = `module-assets/${e.module_id}/`, n = `${t}pages/p${e.asset_version}/`, r = /^[0-9a-f]{64}$/.test(e.asset_version) ? e.pages.find((e) => e.entry.startsWith(n)) : void 0;
	if (!r && e.source?.kind !== "builtin") return null;
	let i = r ? n : t, a = `pages/dist/presentation-${e.module_id.split("/")[1]}`, o = `${i}${a}.js`, s = `${i}${a}.css`, c = (t) => e.resources.some((e) => e.path === t && /^[0-9a-f]{64}$/.test(e.sha256));
	return !c(o) || e.pages.some((e) => e.entry === o || e.styles.includes(s)) ? null : {
		entry: o,
		style: c(s) ? s : null,
		prefix: i,
		page: r
	};
}
function Ve(e) {
	if (!e || typeof e != "object" || Object.keys(e).some((e) => e !== "presentation" && e !== "mountLogo")) throw Error("invalid_presentation");
	let { presentation: t, mountLogo: n } = e;
	if (!t && !n || Object.hasOwn(e, "mountLogo") && typeof n != "function" || Object.hasOwn(e, "presentation") && (!t || t.schemaVersion !== 1 || Object.keys(t).some((e) => e !== "schemaVersion" && e !== "appearance") || Object.hasOwn(t, "appearance") && !Fe(t.appearance))) throw Error("invalid_presentation");
	return {
		presentation: t,
		mountLogo: n
	};
}
function He(e, t, n, r, i) {
	let a = /* @__PURE__ */ new Map();
	async function o(t, r, i, a) {
		let o = e.defaultView;
		if (!o?.fetch || i.revoked || a.aborted) return null;
		let s = new URL("./" + Re(t), e.location.href);
		if (s.origin !== e.location.origin || !["http:", "https:"].includes(s.protocol)) return null;
		let c = new AbortController(), l = () => c.abort();
		i.scope.signal.addEventListener("abort", l, { once: !0 }), a.addEventListener("abort", l, { once: !0 });
		let u = setTimeout(l, n), d = 4194304;
		try {
			let e = await o.fetch(s.href, {
				credentials: "same-origin",
				mode: "cors",
				redirect: "error",
				signal: c.signal
			});
			if (!e.ok || !e.body || Number(e.headers.get("content-length")) > d) return null;
			let t = [], n = 0, a = e.body.getReader();
			for (; !c.signal.aborted;) {
				let e = await a.read();
				if (e.done) break;
				if (n += e.value.length, n > d) return null;
				t.push(e.value);
			}
			if (c.signal.aborted || i.revoked) return null;
			let l = new Uint8Array(n), u = 0;
			for (let e of t) l.set(e, u), u += e.length;
			return await he(l) === r && !c.signal.aborted && !i.revoked ? l : null;
		} finally {
			l(), clearTimeout(u), i.scope.signal.removeEventListener("abort", l), a.removeEventListener("abort", l);
		}
	}
	async function s(e, t, n) {
		if (!r || !e.runtime_id) throw Error("missing_live_projection");
		let i = await r.bridge.apiPost("admin/module-page-assets", {
			owner: e.module_id,
			page: t.route_id,
			runtime_id: e.runtime_id,
			module_epoch: e.module_epoch
		});
		if (n.revoked) throw Error("asset_revoked");
		if (!i || !Array.isArray(i.resources) || i.resources.length > 128 || !Array.isArray(i.styles)) throw Error("invalid_live_projection");
		if (i.asset_version !== e.asset_version) throw Error("asset_revoked");
		let a = `module-assets/${e.module_id}/pages/p${e.asset_version}/`;
		if (t.entry !== a + i.entry || JSON.stringify(t.styles) !== JSON.stringify(i.styles.map((e) => a + e))) throw Error("invalid_live_projection");
		let o = new Map(e.resources.map((e) => [e.path, e.sha256])), s = /* @__PURE__ */ new Map();
		if (o.size !== e.resources.length) throw Error("invalid_live_projection");
		let c = {
			js: "text/javascript",
			css: "text/css",
			svg: "image/svg+xml",
			png: "image/png",
			jpg: "image/jpeg",
			jpeg: "image/jpeg",
			webp: "image/webp"
		}, l = 0;
		for (let e of i.resources) {
			if (typeof e.path != "string" || typeof e.base64 != "string" || e.base64.length > 5592416 || o.get(a + e.path) !== e.sha256 || s.has(e.path) || typeof e.media_type != "string" || !c[e.path.split(".").pop() || ""] || c[e.path.split(".").pop() || ""] !== e.media_type) throw Error("invalid_live_resource");
			let t;
			try {
				t = Uint8Array.from(atob(e.base64), (e) => e.charCodeAt(0));
			} catch {
				throw Error("invalid_live_resource");
			}
			if (l += t.length, l > 16777216) throw Error("live_resource_budget");
			if (await he(t) !== e.sha256) throw Error("asset_digest_mismatch");
			if (n.revoked) throw Error("asset_revoked");
			s.set(e.path, {
				bytes: t,
				mime: e.media_type
			});
		}
		if (s.size !== o.size) throw Error("incomplete_live_projection");
		let u = s.get(i.entry);
		if (!u || u.mime !== "text/javascript" || i.styles.some((e) => s.get(e)?.mime !== "text/css")) throw Error("invalid_live_projection");
		return {
			entry: i.entry,
			styles: i.styles,
			payload: s
		};
	}
	function c(e, t, n) {
		let r = n.projections.get(t.route_id);
		return r || (r = s(e, t, n), n.projections.set(t.route_id, r)), r;
	}
	function l(e, t) {
		let n = e.get(t);
		if (!n || ![
			"image/svg+xml",
			"image/png",
			"image/jpeg"
		].includes(n.mime)) throw Error("invalid_live_image");
		return new Blob([n.bytes], { type: n.mime });
	}
	async function u(t, r, i, a) {
		if (a.revoked) throw Error("asset_revoked");
		let o = r.get(i);
		if (!o || o.mime !== "text/css") throw Error("invalid_live_style");
		let s = new TextDecoder("utf-8", { fatal: !0 }).decode(o.bytes);
		if (/@import\b|url\s*\(/i.test(s)) throw Error("unsupported_live_style_reference");
		let c = URL.createObjectURL(new Blob([s], { type: "text/css" }));
		await new Promise((r, i) => {
			let o = e.createElement("link");
			o.rel = "stylesheet", o.href = c, o.dataset.moduleStyle = t;
			let s = !1, l = (e) => {
				s || (s = !0, clearTimeout(u), o.onload = null, o.onerror = null, e ? i(e) : r());
			}, u = setTimeout(() => l(Error("style_load_timeout")), n);
			o.onload = () => l(), o.onerror = () => l(Error("style_load_failed")), a.scope.onDispose(() => {
				l(Error("asset_revoked")), o.remove(), URL.revokeObjectURL(c);
			});
			try {
				e.head.append(o);
			} catch {
				l(Error("style_load_failed"));
			}
		});
	}
	function d(t) {
		if (t.revoked || !r) throw Error("asset_revoked");
		let n = new URL(r.runtimeUrl, e.location.href);
		if (n.origin !== e.location.origin || !["http:", "https:"].includes(n.protocol)) throw Error("invalid_shared_runtime");
		return n;
	}
	async function f(e, t, n, r, i = !1) {
		let a = new TextDecoder("utf-8", { fatal: !0 }), o = e.get(t);
		if (!o || o.mime !== "text/javascript" || n.revoked) throw Error("invalid_live_entry");
		let s = a.decode(o.bytes);
		if (i && s.startsWith("// ygl-copy-v1 ")) {
			let e = s.indexOf("\n");
			s = e === -1 ? "" : s.slice(e + 1);
		}
		if (s = s.replace(/(["'])(?:\.\.?\/)+runtime\.js\1/g, JSON.stringify(r.href)), [...s.matchAll(/(?:\bfrom\s*|\bimport\s*\(\s*|\bimport\s*)(["'])([^"']+)\1/g)].map((e) => e[2]).some((e) => e !== r.href)) throw Error("unsupported_live_import");
		let c = URL.createObjectURL(new Blob([s], { type: "text/javascript" }));
		n.scope.onDispose(() => URL.revokeObjectURL(c));
		let l = await import(
			/* @vite-ignore */
			c
);
		if (n.revoked) throw Error("asset_revoked");
		return l;
	}
	async function p(e, t, n) {
		let { entry: r, styles: i, payload: a } = await c(e, t, n), o = d(n);
		for (let t of i) await u(e.module_id, a, t, n);
		let s = await f(a, r, n, o);
		if (typeof s.mount != "function") throw Error("invalid_page_entry");
		return s;
	}
	function m(e) {
		let t = a.get(e);
		if (t) {
			t.revoked = !0;
			try {
				t.scope.dispose(), a.delete(e);
			} catch {}
		}
	}
	function h(e) {
		let t = e.module_id, n = ze(e, ""), r = a.get(t);
		if (r && r.identity !== n && (m(t), r = a.get(t)), !r) {
			let e = {
				identity: n,
				revoked: !1,
				scope: U(() => !e.revoked),
				styles: /* @__PURE__ */ new Map(),
				entries: /* @__PURE__ */ new Map(),
				projections: /* @__PURE__ */ new Map(),
				images: /* @__PURE__ */ new Map()
			};
			a.set(t, e), r = e;
		}
		if (r.revoked) throw Error("asset_revoked");
		return r;
	}
	function g(t, r, i) {
		let a = r.styles.get(i);
		if (a) return a;
		let o = new Promise((a, o) => {
			let s = e.getElementById("module-style-assets"), c = Array.from(s?.content.querySelectorAll("link[data-resource]") || []).find((e) => e.dataset.resource === i && e.rel === "stylesheet");
			if (!c) {
				o(Error("missing_style_projection"));
				return;
			}
			let l = c.cloneNode(!0);
			l.dataset.moduleStyle = t;
			let u = !1, d = (e) => {
				u || (u = !0, clearTimeout(m), l.removeEventListener("load", f), l.removeEventListener("error", p), e ? o(e) : a());
			}, f = () => d(), p = () => d(Error("style_load_failed")), m = setTimeout(() => d(Error("style_load_timeout")), n);
			l.addEventListener("load", f), l.addEventListener("error", p), r.scope.onDispose(() => {
				d(Error("asset_revoked")), l.remove();
			});
			try {
				e.head.append(l);
			} catch {
				d(Error("style_load_failed"));
			}
		});
		return r.styles.set(i, o), o;
	}
	return {
		async moduleCopy(e, t) {
			let n = Be(e);
			if (!n || t.aborted) return null;
			try {
				let r = h(e), i;
				if (n.page) {
					let t = (await (r.projections.get(n.page.route_id) ?? s(e, n.page, r))).payload.get(n.entry.slice(n.prefix.length));
					t?.mime === "text/javascript" && (i = t.bytes);
				} else {
					let a = e.resources.find((e) => e.path === n.entry);
					i = await o(n.entry, a.sha256, r, t);
				}
				return !i || t.aborted || r.revoked || a.get(e.module_id) !== r ? null : Ae(i, new Set(e.pages.map((e) => e.route_id)));
			} catch {
				return null;
			}
		},
		async pageLogo(e, t, n) {
			let r = e.display?.logo_resource;
			if (!n.isCurrent() || e.state !== "loaded" || !e.runtime_id || t.role !== "home" || !e.pages.includes(t) || !r || !/\.(?:svg|png|jpg|jpeg)$/.test(r) || !e.resources.some((e) => e.path === r)) return;
			let i = `module-assets/${e.module_id}/`, o = `${i}pages/p${e.asset_version}/`, s = a.get(e.module_id);
			if (!s || s.revoked || s.identity !== ze(e, "")) return;
			if (!t.entry.startsWith(o)) return e.source?.kind === "builtin" && t.entry.startsWith(i) && r.startsWith(i) && !r.startsWith(o) ? "./" + Re(r) : void 0;
			if (!r.startsWith(o)) return;
			let c = s.projections.get(t.route_id);
			if (!c) return;
			let { payload: u } = await c;
			if (!n.isCurrent() || s.revoked || a.get(e.module_id) !== s) return;
			let d = URL.createObjectURL(l(u, r.slice(o.length)));
			return n.onDispose(() => URL.revokeObjectURL(d)), d;
		},
		async presentation(e, t = () => !0) {
			let n = Be(e);
			if (!n) return null;
			let r = h(e), a = n.page ? await c(e, n.page, r) : null;
			if (r.revoked || !t()) throw Error("asset_revoked");
			let o = a ? d(r) : null;
			if (!a && !i) throw Error("missing_presentation_projection");
			if (n.style) {
				if (a) {
					let t = r.styles.get(n.style);
					t || (t = u(e.module_id, a.payload, n.style.slice(n.prefix.length), r), r.styles.set(n.style, t)), await t;
				} else await g(e.module_id, r, n.style);
			}
			if (r.revoked || !t()) throw Error("asset_revoked");
			r.presentation ||= (async () => Ve(a && o ? await f(a.payload, n.entry.slice(n.prefix.length), r, o, !0) : await i(n.entry)))();
			let s = await r.presentation;
			if (r.revoked || !t()) throw Error("asset_revoked");
			return s;
		},
		async image(e, t) {
			let n = `module-assets/${e.module_id}/pages/p${e.asset_version}/`;
			if (e.state !== "loaded" || !e.runtime_id || t !== e.display?.logo_resource || !t.startsWith(n) || !e.resources.some((e) => e.path === t) || !/\.(?:svg|png|jpg|jpeg)$/.test(t)) throw Error("invalid_live_image");
			let r = e.pages.find((e) => e.entry.startsWith(n));
			if (!r) throw Error("missing_live_projection");
			let i = h(e), a = i.images.get(t);
			return a || (a = (async () => {
				let { payload: a } = await c(e, r, i);
				if (i.revoked) throw Error("invalid_live_image");
				let o = URL.createObjectURL(l(a, t.slice(n.length)));
				return i.scope.onDispose(() => URL.revokeObjectURL(o)), o;
			})(), i.images.set(t, a)), a;
		},
		async load(e, n) {
			let r = h(e);
			if ((/* @__PURE__ */ RegExp("/pages/p[0-9a-f]{64}/")).test(n.entry)) {
				let t = r.entries.get(n.entry);
				return t || (t = p(e, n, r), r.entries.set(n.entry, t)), t;
			}
			let i = n.styles.map((t) => g(e.module_id, r, t)), a = r.entries.get(n.entry);
			a || (a = Promise.resolve().then(() => t(n.entry)), r.entries.set(n.entry, a));
			let [o] = await Promise.all([a, ...i]);
			if (r.revoked) throw Error("asset_revoked");
			return o;
		},
		invalidate: m,
		invalidateAll() {
			for (let e of a.keys()) this.invalidate(e);
		},
		retryCleanup() {
			for (let [e, t] of a) t.revoked && this.invalidate(e);
		},
		get cleanupPending() {
			return [...a.values()].some((e) => e.revoked);
		}
	};
}
//#endregion
//#region src/i18n/page-language.ts
var Ue = (e) => typeof e == "object" && !!e && !Array.isArray(e);
function We(e) {
	if (!Ue(e) || !Ue(e["game_link/core"])) return null;
	let t = e["game_link/core"];
	if (typeof t.revision != "number" || !Number.isSafeInteger(t.revision) || t.revision < 0 || !Ue(t.fields) || !Ue(t.fields.page_locale)) return null;
	let n = t.fields.page_locale;
	return typeof n.present != "boolean" || n.source !== (n.present ? "sqlite" : "default") ? null : n.state === "invalid" && n.value === null && n.present ? {
		revision: t.revision,
		preference: "auto"
	} : n.state !== "valid" || typeof n.value != "string" ? null : {
		revision: t.revision,
		preference: ye(n.value)
	};
}
//#endregion
//#region src/controller.ts
function Ge({ bridge: e, container: t, window: n, loadPage: r, runtimeUrl: i, changed: a, timeoutMs: o = 8e3, expectedPlugin: s = "astrbot_plugin_yomihime_game_link", expectedPage: c = "00-game-link", confirmClear: l = async () => !1 }) {
	let u = "auto", d = -1, f, p = "shell.connecting", m = !1, h = (e, t = !1) => {
		p = e, m = t;
	}, g = {
		catalog: null,
		busy: !1,
		stale: !1,
		get messageKey() {
			return p;
		},
		get message() {
			return C(this.locale, p) + (m ? (this.locale === "en-US" ? " " : "") + C(this.locale, "shell.reopen") : "");
		},
		theme: "light",
		locale: _e,
		selected: null,
		mounted: !1,
		cleanupPending: !1,
		home: !0,
		modules: !1,
		settings: !1,
		settingsOwner: null,
		moduleOwner: null,
		moduleSection: null
	}, _ = !1, v = !1, y = 0, b = 0, x = "", S = !1, w, T = null, E = "", D = "", O = null, k = He(t.ownerDocument, r, o, i ? {
		bridge: e,
		runtimeUrl: i
	} : void 0), A = /* @__PURE__ */ new Map(), j = /* @__PURE__ */ new Set(), M = /* @__PURE__ */ new Map(), N = () => I ? "shell.assetsRevoked" : M.get(g.selected?.owner || "") || "shell.assetsRevoked";
	function F(e, t) {
		if (t === "mount") return "shell.mountFailed";
		let n = e, r = [
			n?.code,
			n?.error_code,
			n?.message
		];
		return [n?.status, n?.response?.status].some((e) => e === 401 || e === 403) || r.includes("admin_authorization_denied") ? "shell.authFailed" : r.some((e) => typeof e == "string" && [
			"asset_revoked",
			"page_revoked",
			"stale_context",
			"revision_conflict"
		].includes(e)) ? "shell.assetsRevoked" : r.includes("invalid_page_entry") ? "shell.mountFailed" : r.includes("asset_digest_unavailable") ? "shell.digestUnavailable" : r.some((e) => typeof e == "string" && [
			"asset_digest_mismatch",
			"invalid_live_projection",
			"invalid_live_resource",
			"incomplete_live_projection",
			"live_resource_budget",
			"invalid_live_style",
			"invalid_live_entry",
			"invalid_shared_runtime",
			"unsupported_live_style_reference",
			"unsupported_live_import"
		].includes(e)) ? "shell.digestMismatch" : t === "bootstrap" ? "shell.serviceUnavailable" : "shell.assetsFailed";
	}
	let I = !1, L = !1, R = "", z = 0, B = -1;
	function V() {
		if (!T || !O?.isCurrent() || !R) return null;
		try {
			if (T.navigationImpact === void 0) return null;
			if (typeof T.navigationImpact != "function") throw Error();
			let e = T.navigationImpact();
			if (!e || typeof e != "object" || Object.keys(e).sort().join(",") !== "credentials,ordinary,pending,version" || typeof e.ordinary != "boolean" || typeof e.credentials != "boolean" || typeof e.pending != "boolean" || !Number.isSafeInteger(e.version) || e.version < 0 || e.version < B) throw Error();
			return B = e.version, Object.freeze({
				owner: R,
				ordinary: e.ordinary,
				credentials: e.credentials,
				pending: e.pending,
				version: e.version,
				notification: z,
				blocked: !1
			});
		} catch {
			return Object.freeze({
				owner: R,
				ordinary: !1,
				credentials: !1,
				pending: !1,
				version: 0,
				notification: z,
				blocked: !0
			});
		}
	}
	let H = null, W = /* @__PURE__ */ new Set(), ie = (e) => new Promise((t, n) => {
		let r = setTimeout(() => {
			W.delete(r), n(Error("timeout"));
		}, o);
		W.add(r), e.then(t, n).finally(() => {
			clearTimeout(r), W.delete(r);
		});
	});
	function K() {
		if (g.settings) return null;
		let e = g.catalog?.modules?.find((e) => e.module_id === g.selected?.owner), t = e?.pages.find((e) => e.route_id === g.selected?.route);
		return e?.state === "loaded" && t ? {
			module: e,
			page: t
		} : null;
	}
	function q(e) {
		return Object.freeze({
			theme: g.theme,
			locale: g.locale,
			available: v && !g.busy && !g.stale && !H && !I && !j.has(e.module_id),
			owner: e.module_id,
			runtimeId: e.runtime_id,
			epoch: e.module_epoch,
			boundary: x
		});
	}
	function ae() {
		g.cleanupPending = H !== null || k.cleanupPending, g.cleanupPending && h("shell.cleanupPending");
	}
	function J(e) {
		j.add(e), R === e && Z(), k.invalidate(e), ae();
	}
	function Y(e) {
		let t = new Map((e.modules || []).filter((e) => e.state === "loaded").map((e) => [e.module_id, ze(e, x)]));
		if (L) {
			for (let [e, n] of A) t.get(e) !== n && J(e);
			for (let e of t.keys()) A.has(e) || J(e);
		}
		A.clear();
		for (let [e, n] of t) A.set(e, n);
		L = !0;
	}
	function X(e) {
		return v && !_ && !I && !j.has(e.module_id) && A.get(e.module_id) === ze(e, x);
	}
	function Z() {
		H ||= (b++, z++, B = -1, D = "", E = "", g.mounted = !1, {
			scope: O,
			page: T,
			scopeDone: O === null,
			pageDone: T === null,
			domDone: !1
		});
		let e = H, n = [];
		if (!e.scopeDone) try {
			e.scope.dispose(), e.scopeDone = !0;
		} catch (e) {
			n.push(e);
		}
		if (e.scopeDone && !e.pageDone) try {
			e.page.dispose(), e.pageDone = !0;
		} catch (e) {
			n.push(e);
		}
		if (e.scopeDone && e.pageDone && !e.domDone) try {
			t.replaceChildren(), e.domDone = !0;
		} catch (e) {
			n.push(e);
		}
		e.scopeDone && e.pageDone && e.domDone && (O = null, T = null, H = null, R = ""), ae();
	}
	async function Q() {
		if (H) {
			a();
			return;
		}
		let n = K();
		if (!n || !v) {
			Z(), !g.cleanupPending && (I || j.has(g.selected?.owner || "")) && h(N(), !0), a();
			return;
		}
		let { module: r, page: i } = n, o = G(r, i, x);
		if (!X(r)) {
			Z(), g.cleanupPending || h(N(), !0), a();
			return;
		}
		if (o === E && T) {
			T.update(q(r)), a();
			return;
		}
		if (o === D) return;
		if (Z(), H) {
			a();
			return;
		}
		D = o, R = r.module_id;
		let s = b, c = U(() => !_ && b === s && K() !== null);
		O = c;
		let u = "load";
		try {
			let n = await ie(k.load(r, i));
			if (!c.isCurrent() || D !== o) return;
			if (!n || typeof n.mount != "function") throw u = "mount", Error("invalid_page_entry");
			let s = t.ownerDocument.createElement("div");
			s.className = "module-view", s.dataset.owner = r.module_id, t.append(s), u = "bootstrap";
			let d;
			try {
				d = await P({
					onDispose: (e) => c.onDispose(e),
					bridge: e,
					binding: {
						owner: r.module_id,
						page: i.route_id,
						runtime_id: r.runtime_id,
						module_epoch: r.module_epoch
					},
					capabilityId: i.capability_id,
					isCurrent: () => c.isCurrent() && !g.stale && !g.busy && v,
					confirmClear: (e, t, n) => l(r.module_id, e, t, n)
				});
			} catch (e) {
				if (!c.isCurrent() || D !== o) return;
				throw e;
			}
			if (!c.isCurrent() || D !== o) return;
			let f;
			if (i.role === "home" && q(r).available) {
				try {
					f = await k.pageLogo(r, i, c);
				} catch {}
				let e = K();
				if (!c.isCurrent() || D !== o || !e || G(e.module, e.page, x) !== o) return;
				(e.page.role !== "home" || !q(e.module).available) && (f = void 0);
			}
			u = "mount";
			let p = n.mount(s, Object.freeze({
				routeId: i.route_id,
				context: q(r),
				services: d,
				scope: c,
				...f === void 0 ? {} : { logoResourceUrl: f },
				onNavigationStateChange: () => {
					c.isCurrent() && (z++, a());
				}
			}));
			if (!p || typeof p.update != "function" || typeof p.dispose != "function") throw Error("invalid_page_instance");
			T = p, E = o, D = "", g.mounted = !0, a();
		} catch (e) {
			!_ && !I && !j.has(r.module_id) && (M.set(r.module_id, F(e, u)), J(r.module_id), !g.cleanupPending && g.selected?.owner === r.module_id && h(N(), !0), a());
		}
	}
	function oe() {
		let e = n.location.hash;
		if (g.settings = e === "#/settings", g.modules = e === "#/modules", g.home = !e || e === "#/" || e === "#", g.settingsOwner = null, g.moduleOwner = null, g.moduleSection = null, g.selected = null, g.settings || g.home || g.modules) return;
		let t = /^#\/module\/([^/]+)(\/\-\/queries)?$/.exec(e);
		if (t) {
			try {
				g.moduleOwner = decodeURIComponent(t[1]), g.moduleSection = t[2] ? "queries" : "home";
				let e = g.catalog?.modules?.find((e) => e.module_id === g.moduleOwner), n = e?.pages.find((e) => e.role === "home");
				!t[2] && n && (g.selected = {
					owner: e.module_id,
					route: n.route_id
				});
			} catch {}
			return;
		}
		g.selected = ne(e), g.moduleOwner = g.selected?.owner || null;
		let r = g.catalog?.modules?.find((e) => e.module_id === g.moduleOwner)?.pages.find((e) => e.route_id === g.selected?.route);
		g.moduleSection = r?.role === "config" ? "config" : r?.role === "home" ? "home" : r ? "queries" : null;
	}
	function se() {
		let e = be(u, f), n = e !== g.locale;
		return g.locale = e, t.ownerDocument.documentElement.lang = e, t.ownerDocument.title = C(e, "shell.brandShort"), n;
	}
	function ce(e) {
		if (!v || _ || I) return;
		let t = We(e);
		if (!t || t.revision < d || (d = t.revision, u = t.preference, !se())) return;
		let n = K();
		n && T && T.update(q(n.module)), a();
	}
	async function le() {
		try {
			ce(await ie(e.apiPost("admin/read", { scope: "page_locale" })));
		} catch {}
	}
	async function ue() {
		if (_ || !v || g.busy) return;
		let t = ++y;
		g.busy = !0, g.stale = g.catalog !== null, h(g.stale ? "shell.refreshStale" : "shell.catalogLoading"), le();
		let n = K();
		n && T && T.update(q(n.module)), a();
		try {
			let n = ee(await ie(e.apiGet("catalog", {})));
			if (_ || t !== y) return;
			Y(n), g.catalog = n, g.busy = !1, g.stale = !1, g.cleanupPending || h("shell.catalogReady"), oe(), await Q();
		} catch {
			if (_ || t !== y) return;
			g.busy = !1, g.stale = g.catalog !== null, h("shell.catalogFailed");
			let e = K();
			e && T && T.update(q(e.module)), a();
		}
	}
	function de(e, t = !1) {
		if (_ || I || !t && S) return;
		let n = () => {
			I = !0, y++, v = !1, g.busy = !1, g.stale = g.catalog !== null, Z(), k.invalidateAll(), ae(), g.cleanupPending || h("shell.assetsRevoked", !0), a();
		}, r;
		try {
			if (r = re(e), !Object.hasOwn(e, "pluginName") || !Object.hasOwn(e, "pageName") || e.pluginName !== s || e.pageName !== c) throw Error("wrong_page");
		} catch {
			S = !0, n();
			return;
		}
		if (S && (!v || r !== x)) {
			n();
			return;
		}
		if (g.theme = typeof e.isDark == "boolean" ? e.isDark ? "dark" : "light" : e.theme === "dark" ? "dark" : "light", f = e.locale, se(), S) {
			let e = K();
			e && T && T.update(q(e.module)), a();
			return;
		}
		S = !0, x = r, v = !0, ue();
	}
	let fe = () => {
		oe(), Q(), t.ownerDocument.getElementById("page-root")?.focus({ preventScroll: !0 }), n.scrollTo({
			top: 0,
			left: 0,
			behavior: "instant"
		});
	};
	return {
		state: g,
		selected: K,
		refresh: ue,
		applyLanguageSnapshot: ce,
		canExecuteModule: X,
		navigationImpact: V,
		refuseNavigation() {
			h("shell.navigationBlocked"), a();
		},
		selectModules() {
			n.location.hash = "#/modules", oe(), Q();
		},
		selectHome() {
			n.location.hash = "#/", oe(), Q();
		},
		selectModule(e, t = "home") {
			n.location.hash = "#/module/" + encodeURIComponent(e) + (t === "queries" ? "/-/queries" : ""), oe(), Q();
		},
		selectSettings(e) {
			let t = g.catalog?.modules?.find((t) => t.module_id === e)?.pages.find((e) => e.role === "config");
			n.location.hash = e ? t ? te(e, t.route_id) : "#/module/" + encodeURIComponent(e) : "#/settings", oe(), Q();
		},
		select(e, t) {
			n.location.hash = te(e, t), oe(), Q();
		},
		retryCleanup() {
			g.cleanupPending && (H && Z(), k.retryCleanup(), ae(), g.cleanupPending || (I || j.has(g.selected?.owner || "") ? h(N(), !0) : h("shell.cleanupDone"), _ || Q()), a());
		},
		start() {
			if (!_) {
				if (n.addEventListener("hashchange", fe), !e?.ready || !e?.onContext || !e?.apiGet || !e?.apiPost) {
					h("shell.bridgeMissing"), a();
					return;
				}
				w = e.onContext((e) => de(e, !0)), ie(Promise.resolve(e.ready())).then((e) => de(e)).catch(() => {
					!v && !_ && (h("shell.bridgeFailed"), a());
				});
			}
		},
		dispose() {
			if (!_) {
				_ = !0, y++, v = !1, w?.(), n.removeEventListener("hashchange", fe);
				for (let e of W) clearTimeout(e);
				W.clear(), Z(), k.invalidateAll(), ae();
			}
		}
	};
}
//#endregion
//#region src/module-presentation.ts
function Ke(e) {
	let t = e.display?.logo_resource;
	if (!t) return null;
	let n = `module-assets/${e.module_id}/pages/p${e.asset_version}/`;
	return {
		path: t,
		live: t.startsWith(n)
	};
}
function qe(e, t, n) {
	let r = /* @__PURE__ */ new Map(), i = !1;
	function a(e) {
		let t = e.surface;
		if (!t) return !0;
		if (t.retiring = !0, t.shown = !1, t.mounting) return !1;
		try {
			return t.scope.dispose(), t.handle &&= (t.handle.dispose(), null), t.node?.remove(), e.surface = null, !0;
		} catch {
			return !1;
		}
	}
	function o(t) {
		if (t.revoked = !0, t.url = null, !a(t)) return;
		let n = t.module.module_id;
		e.invalidate(n), r.delete(n);
	}
	function s(e, n) {
		if (!n.scope.isCurrent() || n.node || !n.host || !e.url || !e.exports?.mountLogo || e.failed) return;
		let r = n.host.ownerDocument.createElement("span");
		n.node = r, n.mounting = !0;
		try {
			n.host.append(r);
			let t = e.exports.mountLogo(r, Object.freeze({
				resourceUrl: e.url,
				context: e.context,
				appearance: e.appearance,
				scope: n.scope
			}));
			if (t && typeof t.dispose == "function" && (n.handle = t), !n.handle || typeof t.update != "function") throw Error("invalid_logo_handle");
			n.shown = n.scope.isCurrent();
		} catch {
			e.failed = !0, n.retiring = !0;
		} finally {
			n.mounting = !1, e.revoked ? o(e) : n.scope.isCurrent() || a(e), t();
		}
	}
	function c(r) {
		if (r.surface || r.failed || !n(r.module) || !Be(r.module)) return;
		let o = {
			scope: U(() => !i && !r.revoked && r.surface === o && !o.retiring && n(r.module)),
			host: null,
			node: null,
			handle: null,
			mounting: !1,
			retiring: !1,
			shown: !1,
			bind(e) {
				e && o.scope.isCurrent() && (o.host = e, s(r, o));
			}
		};
		r.surface = o, e.presentation(r.module, () => o.scope.isCurrent()).then((e) => {
			o.scope.isCurrent() && (r.exports = e, r.appearance = Ie(r.context.theme, e?.presentation?.appearance), s(r, o), t());
		}).catch(() => {
			o.scope.isCurrent() && (r.failed = !0, a(r), t());
		});
	}
	function l(e, t) {
		let n = e.context;
		if (n.theme === t.theme && n.locale === t.locale && n.available === t.available) return;
		e.context = t, e.appearance = Ie(t.theme, e.exports?.presentation?.appearance);
		let r = e.surface;
		if (r?.scope.isCurrent() && r.handle) try {
			r.handle.update(t, e.appearance);
		} catch {
			e.failed = !0, a(e);
		}
	}
	function u(u, d, f) {
		if (i) return;
		let p = new Map(u.filter((e) => e.state === "loaded" && e.runtime_id).map((e) => {
			let t = JSON.stringify([
				ze(e, d.boundary),
				e.source?.kind,
				e.display?.logo_resource
			]);
			return [e.module_id, {
				module: e,
				identity: t
			}];
		}));
		for (let [e, t] of r) if (!t.revoked) {
			if (p.get(e)?.identity !== t.identity) o(t);
			else {
				let e = n(t.module);
				!e && t.exports && (t.exports = null, t.appearance = Ie(t.context.theme)), (!f || !e) && !t.surface?.retiring && a(t);
			}
		}
		if (f) for (let [n, { module: a, identity: o }] of p) {
			let u = r.get(n);
			if (u?.revoked) continue;
			let f = Object.freeze({
				...d,
				owner: n,
				runtimeId: a.runtime_id,
				epoch: a.module_epoch
			});
			if (u) {
				l(u, f), c(u);
				continue;
			}
			let p = Ke(a), m = {
				module: a,
				identity: o,
				context: f,
				url: p && !p.live && a.source?.kind === "builtin" ? "./" + Re(p.path) : null,
				appearance: Ie(f.theme),
				exports: null,
				surface: null,
				revoked: !1,
				failed: !1
			};
			r.set(n, m), p?.live && e.image(a, p.path).then((e) => {
				i || m.revoked || r.get(n) !== m || (m.url = e, m.surface && s(m, m.surface), t());
			}).catch(() => {}), c(m);
		}
	}
	return {
		sync: u,
		view(e) {
			let t = r.get(e);
			return !t || t.revoked ? null : {
				url: t.url,
				appearance: t.appearance,
				shown: t.surface?.shown === !0,
				bind: t.surface?.bind
			};
		},
		revoke() {
			for (let e of r.values()) e.revoked || o(e);
		},
		close() {
			i = !0, this.revoke();
		},
		retryCleanup() {
			e.retryCleanup();
			for (let e of r.values()) e.revoked ? o(e) : e.surface?.retiring && a(e);
		},
		get cleanupPending() {
			return e.cleanupPending || [...r.values()].some((e) => e.surface?.retiring);
		}
	};
}
//#endregion
//#region src/navigation.ts
function Je(e) {
	e && (e.focus({ preventScroll: !0 }), e.scrollIntoView({
		block: "start",
		inline: "nearest",
		behavior: "instant"
	}));
}
//#endregion
//#region src/setting-choices.ts
var Ye = (e) => e.group === "reply_style" && (e.module_id === "game_link/core" ? e.name === "image_theme" : e.name === "reply_theme"), Xe = (e) => Ye(e) && e.module_id !== "game_link/core" && e.default === null && e.choices?.[0]?.value === null, Ze = (e) => e.choices?.map((e) => e.value) ?? e.value_schema?.enum ?? (e.value_schema?.type === "boolean" ? [!1, !0] : null), Qe = (e) => typeof e == "object" && !!e && !Array.isArray(e) && [Object.prototype, null].includes(Object.getPrototypeOf(e)), $e = (e, t) => Qe(e) && Object.keys(e).sort().join("\0") === [...t].sort().join("\0"), et = /^[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*$/, $ = (e = "invalid_config") => {
	throw Error(e);
}, tt = (e) => JSON.stringify([e.module_id, e.name]), nt = (e, t) => e.fields.filter((e) => e.module_id === t), rt = (e) => [...e].length;
function it(e, t = 32, n = 65536) {
	let r = /* @__PURE__ */ new Set(), i = 0;
	function a(e, o) {
		if ((++i > n || o > t) && $(), typeof e == "string") {
			rt(e) > 4096 && $();
			return;
		}
		if (!(e === null || typeof e == "boolean" || typeof e == "number" && Number.isFinite(e))) {
			if ((!Qe(e) && !Array.isArray(e) || r.has(e)) && $(), r.add(e), Array.isArray(e)) {
				Object.keys(e).length !== e.length && $();
				for (let t of e) a(t, o + 1);
			} else for (let [t, n] of Object.entries(e)) a(t, o + 1), a(n, o + 1);
			r.delete(e);
		}
	}
	a(e, 0), new TextEncoder().encode(JSON.stringify(e)).length > 262144 && $();
}
function at(e, t) {
	return e === null ? !0 : e.enum && !e.enum.includes(t) ? !1 : e.type === "string" ? typeof t == "string" && (e.minLength === void 0 || rt(t) >= e.minLength) && (e.maxLength === void 0 || rt(t) <= e.maxLength) : ["integer", "number"].includes(e.type) ? (e.type === "integer" ? Number.isSafeInteger(t) : typeof t == "number" && Number.isFinite(t)) && (e.minimum === void 0 || t >= e.minimum) && (e.maximum === void 0 || t <= e.maximum) : e.type === "boolean" ? typeof t == "boolean" : e.type === "array" ? Array.isArray(t) && t.every((t) => at(e.items, t)) : e.type === "object" && Qe(t) && (e.required || []).every((e) => Object.hasOwn(t, e)) && Object.entries(t).every(([t, n]) => Object.hasOwn(e.properties || {}, t) && at(e.properties[t], n));
}
function ot(e, t = 0) {
	(!Qe(e) || t > 16 || ![
		"string",
		"integer",
		"number",
		"boolean",
		"object",
		"array"
	].includes(e.type)) && $();
	let n = ["type", "description"];
	if ("description" in e && (typeof e.description != "string" || !e.description.trim()) && $(), e.type === "object") {
		n.push("properties", "required", "additionalProperties"), ("properties" in e && !Qe(e.properties) || "additionalProperties" in e && e.additionalProperties !== !1) && $();
		let r = e.properties || {};
		for (let [e, n] of Object.entries(r)) e.trim() || $(), ot(n, t + 1);
		"required" in e && (!Array.isArray(e.required) || new Set(e.required).size !== e.required.length || !e.required.every((e) => typeof e == "string" && Object.hasOwn(r, e))) && $();
	} else if (e.type === "array") n.push("items"), ot(e.items, t + 1);
	else {
		n.push("enum");
		let t = e.type === "string" ? ["minLength", "maxLength"] : ["integer", "number"].includes(e.type) ? ["minimum", "maximum"] : [];
		n.push(...t);
		for (let n of t) n in e && (!Number.isFinite(e[n]) || e.type !== "number" && !Number.isSafeInteger(e[n]) || e.type === "string" && e[n] < 0) && $();
		t.length && t.every((t) => t in e) && e[t[0]] > e[t[1]] && $(), "enum" in e && (!Array.isArray(e.enum) || !e.enum.length || new Set(e.enum).size !== e.enum.length || !e.enum.every((t) => at({
			...e,
			enum: void 0
		}, t))) && $();
	}
	Object.keys(e).some((e) => !n.includes(e)) && $();
}
function st(e) {
	it(e), (!$e(e, ["schema_version", "fields"]) || e.schema_version !== 1 || !Array.isArray(e.fields) || e.fields.length > 128) && $();
	let t = [
		"module_id",
		"name",
		"description",
		"group",
		"value_schema",
		"default",
		"required",
		"readable",
		"editable",
		"blocked_reason"
	], n = /* @__PURE__ */ new Set();
	for (let r of e.fields) if ((!Qe(r) || !$e(r, Object.hasOwn(r, "choices") ? [...t, "choices"] : t) || typeof r.module_id != "string" || r.module_id.split("/").length !== 2 || !r.module_id.split("/").every((e) => et.test(e)) || typeof r.name != "string" || !r.name || rt(r.name) > 128 || /[\s\x00-\x1f]/u.test(r.name) || typeof r.description != "string" || !(r.group === null || typeof r.group == "string" && et.test(r.group)) || ![
		r.required,
		r.readable,
		r.editable
	].every((e) => typeof e == "boolean")) && $(), (r.blocked_reason === null ? !r.readable || !r.editable : r.blocked_reason === "not_granted" ? r.readable || r.editable : r.blocked_reason !== "semantic_validator_unavailable" || !r.readable || r.editable) && $(), n.has(tt(r)) && $(), n.add(tt(r)), r.value_schema !== null && (it(r.value_schema, 16, 2048), ot(r.value_schema), r.default !== null && !at(r.value_schema, r.default) && $()), Object.hasOwn(r, "choices")) {
		(!Ye(r) || r.value_schema?.type !== "string" || !Array.isArray(r.value_schema.enum) || !Array.isArray(r.choices)) && $();
		let e = r.module_id !== "game_link/core", t = e ? [null, ...r.value_schema.enum] : r.value_schema.enum;
		(e ? r.default !== null : !at(r.value_schema, r.default)) && $(), (r.choices.length !== t.length || !r.choices.every((e, n) => $e(e, ["value", "label"]) && e.value === t[n] && typeof e.label == "string" && e.label.trim().length > 0 && rt(e.label) <= 128 && !/[\p{Cc}\p{Cf}\p{Cs}]/u.test(e.label))) && $();
	}
	let r = JSON.parse(JSON.stringify(e)), i = (e) => {
		if (e && typeof e == "object") {
			for (let t of Object.values(e)) i(t);
			Object.freeze(e);
		}
		return e;
	};
	return i(r);
}
function ct(e, t) {
	t || $(), it(e);
	let n = [...new Set(t.fields.filter((e) => e.readable).map((e) => e.module_id))];
	$e(e, n) || $();
	for (let r of n) {
		let n = e[r], i = nt(t, r).filter((e) => e.readable);
		(!$e(n, ["revision", "fields"]) || !Number.isSafeInteger(n.revision) || n.revision < 1 || !$e(n.fields, i.map((e) => e.name))) && $();
		for (let e of i) {
			let t = n.fields[e.name];
			(!$e(t, [
				"value",
				"state",
				"present",
				"source"
			]) || !["valid", "invalid"].includes(t.state) || typeof t.present != "boolean" || !["sqlite", "default"].includes(t.source) || (t.state === "invalid" ? t.value !== null : !(t.value === null && Xe(e) && t.present === !1 && t.source === "default") && !at(e.value_schema, t.value))) && $();
		}
	}
	return e;
}
var lt = (e) => e.value_schema !== null && [
	"string",
	"integer",
	"number",
	"boolean"
].includes(e.value_schema.type);
function ut(e, t) {
	let n = e.value_schema, r = t;
	if (n.enum || n.type === "boolean") {
		let n = Ze(e);
		(!/^\d+$/.test(t) || !Object.hasOwn(n, Number(t))) && $(), r = n[Number(t)];
	} else ["integer", "number"].includes(n.type) && ((typeof t != "string" || !t.trim() || !/^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:e[+-]?\d+)?$/i.test(t.trim())) && $(), r = Number(t));
	return !(r === null && Xe(e)) && !at(n, r) && $(), r;
}
function dt(e, t, n, r) {
	(!r || !Qe(n) || !Number.isSafeInteger(t) || t < 1) && $();
	let i = nt(r, e), a = [];
	(!i.length || Object.keys(n).some((e) => !i.some((t) => t.name === e))) && $();
	for (let [e, t] of Object.entries(n)) {
		let n = i.find((t) => t.name === e);
		if ((!Qe(t) || ![
			"keep",
			"replace",
			"clear"
		].includes(t.mode)) && $(), t.mode === "keep") continue;
		(!n.readable || !n.editable || !lt(n)) && $("admin_authorization_denied");
		let r = t.mode === "clear" ? null : ut(n, t.value);
		a.push(t.mode === "clear" || r === null && Xe(n) ? {
			field: e,
			mode: "clear"
		} : {
			field: e,
			mode: "replace",
			value: r
		});
	}
	return a.length || $("select_changes"), {
		module_id: e,
		expected_revision: t,
		updates: a
	};
}
function ft(e) {
	it(e);
	let t = [
		"state",
		"reason_code",
		"ready",
		"source",
		"generation",
		"revision",
		"inventory_digest",
		"unknown_count",
		"impact"
	], n = [
		"storage_security",
		"environment_present",
		"environment_matches",
		"recovery_action"
	], r = Object.hasOwn(e || {}, "storage_security");
	(!$e(e, r ? [...t, ...n] : t) || ![
		"ready",
		"needs_restore",
		"source_conflict",
		"initialization_failed",
		"unknown"
	].includes(e.state) || typeof e.reason_code != "string" || !/^[a-z_]{1,64}$/.test(e.reason_code) || typeof e.ready != "boolean" || e.ready !== (e.state === "ready") || ![
		"unselected",
		"environment",
		"managed"
	].includes(e.source) || !Number.isSafeInteger(e.generation) || e.generation < 0 || !Number.isSafeInteger(e.revision) || e.revision < 0 || typeof e.inventory_digest != "string" || !(/^[0-9a-f]{64}$/.test(e.inventory_digest) || e.inventory_digest === "") || !Number.isSafeInteger(e.unknown_count) || e.unknown_count < 0 || !Array.isArray(e.impact) || e.impact.length > 128) && $("operation_unavailable");
	for (let t of e.impact) (!$e(t, [
		"module_id",
		"config_count",
		"grant_count"
	]) || typeof t.module_id != "string" || t.module_id.length > 128 || !t.module_id.split("/").every((e) => et.test(e)) || !Number.isSafeInteger(t.config_count) || t.config_count < 0 || !Number.isSafeInteger(t.grant_count) || t.grant_count < 0) && $("operation_unavailable");
	let i = e.storage_security === "blocked" && e.environment_present === null && e.environment_matches === null;
	return r && (![
		"private",
		"legacy_review_required",
		"blocked"
	].includes(e.storage_security) || !i && (typeof e.environment_present != "boolean" || typeof e.environment_matches != "boolean") || ![
		null,
		"adopt_environment",
		"resume_migration",
		"retry",
		"restore"
	].includes(e.recovery_action)) && $("operation_unavailable"), e;
}
//#endregion
//#region src/management-requests.js
var pt = /* @__PURE__ */ new Set([
	"catalog",
	"read",
	"update",
	"recover",
	"master-key-status",
	"master-key-retry",
	"master-key-restore",
	"master-key-reset",
	"master-key-adopt-environment",
	"master-key-migration-plan",
	"legacy-config-plan",
	"legacy-config-execute"
]);
function mt(e, t, n = !1) {
	return (!$e(e, n ? [
		"policy_id",
		"status",
		"target_revision",
		"migration_pending",
		"written"
	] : [
		"policy_id",
		"status",
		"source_revision",
		"target_revision",
		"migration_pending",
		"written"
	]) || e.policy_id !== t || ![
		"migration_pending",
		"already_configured",
		"not_applicable",
		"copied"
	].includes(e.status) || !Number.isSafeInteger(e.target_revision) || e.target_revision < 1 || !n && (!Number.isSafeInteger(e.source_revision) || e.source_revision < 1) || typeof e.migration_pending != "boolean" || typeof e.written != "boolean" || !n && e.written || e.migration_pending !== (e.status === "migration_pending")) && $("operation_unavailable"), Object.freeze({ ...e });
}
function ht(e) {
	return (!$e(e, [
		"operation_id",
		"source_identity",
		"generation",
		"revision",
		"inventory_digest",
		"snapshot_digest",
		"files_digest",
		"file_count",
		"source_retained",
		"requires_stopped_host"
	]) || typeof e.operation_id != "string" || !e.operation_id || e.operation_id.length > 128 || typeof e.source_identity != "string" || !e.source_identity || e.source_identity.length > 256 || ![
		e.generation,
		e.revision,
		e.file_count
	].every((e) => Number.isSafeInteger(e) && e >= 0) || ![
		e.inventory_digest,
		e.snapshot_digest,
		e.files_digest
	].every((e) => typeof e == "string" && /^[0-9a-f]{64}$/.test(e)) || e.source_retained !== !0 || e.requires_stopped_host !== !0) && $("operation_unavailable"), Object.freeze({ ...e });
}
function gt(e, t) {
	return async function(n, r, i) {
		pt.has(n) || $("operation_unavailable"), t(i) || $("stale_context");
		let a = await e.apiPost(`admin/${n}`, r);
		return t(i) || $("stale_context"), n === "catalog" ? st(a) : n === "read" ? a : n.startsWith("legacy-config-") ? mt(a, r.policy_id, n === "legacy-config-execute") : n === "master-key-migration-plan" ? ht(a) : n.startsWith("master-key-") ? ft(a) : (n === "update" && (!$e(a, ["module_id", "revision"]) || a.module_id !== r.module_id || !Number.isSafeInteger(a.revision) || a.revision <= r.expected_revision) && $("operation_unavailable"), n === "recover" && (!$e(a, ["recovered"]) || a.recovered !== !0) && $("operation_unavailable"), a);
	};
}
//#endregion
//#region src/font-settings.ts
function _t(e) {
	let t = e;
	if (!t || typeof t != "object" || !Number.isSafeInteger(t.revision) || t.revision < 0 || ![
		"checking",
		"downloading",
		"ready",
		"unavailable",
		"stopped"
	].includes(t.state) || ![
		"canonical",
		"system",
		"none"
	].includes(t.source) || !(t.error === null || typeof t.error == "string" && /^[a-z_]{1,80}$/.test(t.error)) || typeof t.filename != "string" || !/^[A-Za-z0-9._-]{1,128}\.otf$/.test(t.filename) || !Number.isSafeInteger(t.size) || t.size < 1 || t.size > 20971520 || typeof t.sha256 != "string" || !/^[a-f0-9]{64}$/.test(t.sha256) || typeof t.download_url != "string") throw Error("invalid_font_status");
	return { ...t };
}
function vt(e) {
	return e && /^https:\/\/raw\.githubusercontent\.com\/notofonts\/noto-cjk\/[a-f0-9]{40}\/Sans\/OTF\/SimplifiedChinese\/NotoSansCJKsc-Regular\.otf$/.test(e.download_url) ? e.download_url : null;
}
function yt(e, t = "zh-CN") {
	let n = (e) => C(t, e);
	if (!e) return n("font.unavailable");
	let r = e.source === "system" ? n("font.fallbackSystem") : e.source === "none" ? n("font.fallbackNone") : "";
	return e.state === "ready" && e.source === "canonical" ? n("font.ready") : e.state === "checking" ? n("font.checking") + r : e.state === "downloading" ? n("font.downloading") + r : e.error ? n("font.sourceFailed") + r : (e.source === "system" ? n("font.system") : n("font.standardUnavailable")) + (e.source === "none" ? n("font.fallbackNone") : "");
}
function bt(e, t, n, r, i = () => {}, a = () => "zh-CN") {
	let o = 0, s = !1, c, l = "", u = "", d = "", f = {
		visible: !1,
		busy: !1,
		enabled: !1,
		status: null,
		uploadAvailable: typeof e?.upload == "function",
		refresh: () => void b(),
		retry: () => void x(),
		upload: (e) => void S(e)
	};
	function p() {
		let e = l, t = u, r = d;
		n({
			...f,
			get message() {
				return e ? C(a(), e, { filename: r }) : "";
			},
			get progress() {
				return t ? C(a(), t) : "";
			}
		});
	}
	let m = (e) => !s && f.enabled && o === e, h = () => {
		c !== void 0 && t.clearTimeout(c), c = void 0;
	}, g = (e) => {
		let t = e;
		return [
			"admin_authorization_denied",
			"stale_context",
			"page_revoked",
			"asset_revoked"
		].some((e) => t?.message === e || t?.code === e) || t?.status === 401 || t?.status === 403;
	};
	function _(e) {
		u = "", l = g(e) ? "font.authorizationLost" : e?.message === "revision_conflict" ? "font.conflict" : "font.operationUnknown", f.status = null, g(e) && (f.enabled = !1, r());
	}
	function v() {
		h(), f.enabled && ["checking", "downloading"].includes(f.status?.state || "") && (c = t.setTimeout(() => void b(), 2e3));
	}
	async function y(e, t, n = !1) {
		if (s || !f.enabled || f.busy) return;
		let r = o;
		f.busy = !0, l = "", u = t, h(), p();
		try {
			let t = _t(await e());
			if (!m(r)) return;
			f.status = t, u = "";
		} catch (e) {
			m(r) && (n && i(), _(e));
		} finally {
			m(r) ? (f.busy = !1, p(), v()) : o === r && (f.busy = !1, p());
		}
	}
	async function b() {
		await y(() => e.apiPost("admin/font-status", {}), "font.reading", !0);
	}
	async function x() {
		f.status && !["checking", "downloading"].includes(f.status.state) && await y(() => e.apiPost("admin/font-retry", {}), "font.retrying");
	}
	async function S(t) {
		if (t && f.enabled && !f.busy && f.status && e.upload && !["checking", "downloading"].includes(f.status.state)) {
			if (t.name !== f.status.filename || t.size !== f.status.size) {
				d = f.status.filename, l = "font.invalidFile", p();
				return;
			}
			await y(() => e.upload("admin/font-upload", t), "font.uploading");
		}
	}
	return {
		sync(e, t) {
			let n = e && t;
			(f.visible !== e || f.enabled !== n) && (o++, h(), f.visible = e, f.enabled = n, f.busy = !1, u = "", l = "", f.status = null, p(), n && b());
		},
		invalidate() {
			o++, h(), f.enabled = !1, f.busy = !1, f.status = null, u = "", l = "", p();
		},
		refresh: b,
		dispose() {
			s = !0, o++, h();
		}
	};
}
//#endregion
//#region src/ui/presentation.ts
function xt(e, t) {
	return e.module_id === "game_link/core" && e.name === "page_locale" ? {
		label: C(t, "settings.language"),
		hint: C(t, "settings.languageHint"),
		optionLabels: {
			auto: C(t, "settings.languageAuto"),
			"zh-CN": "简体中文",
			"zh-TW": "繁體中文",
			"ja-JP": "日本語",
			"en-US": "English"
		}
	} : e.module_id === "game_link/core" && e.name === "image_theme" ? { label: C(t, "settings.imageTheme") } : {};
}
function St(e, t) {
	return e === "reply_style" ? C(t, "settings.replyStyle") : e === "page_appearance" ? C(t, "settings.pageAppearance") : e || C(t, "settings.general");
}
//#endregion
//#region src/confirmation.ts
var Ct = (e) => typeof e == "function" ? e() : e;
function wt(e, t = () => "取消") {
	let i = s(null), a = 0, o = !1, c = null;
	function d(t, n, s = !1) {
		if (i.value !== t) return;
		let l = !!c?.contains(e.activeElement);
		i.value = null, t.resolve(n && t.isCurrent()), s && l && r().then(() => r()).then(() => {
			!o && a === t.id && !i.value && (t.canRestoreFocus ?? t.isCurrent)() && e.activeElement === e.body && t.trigger?.isConnected && t.trigger.focus({ preventScroll: !0 });
		});
	}
	function f(e = !1) {
		i.value && d(i.value, !1, e);
	}
	return {
		ask(t) {
			return f(), o || !t.isCurrent() ? Promise.resolve(!1) : new Promise((n) => {
				let o = {
					...t,
					id: ++a,
					trigger: t.trigger ?? e.activeElement,
					resolve: n
				};
				i.value = o, r().then(() => {
					i.value === o && o.isCurrent() && c?.querySelector("[data-confirm-cancel]")?.focus({ preventScroll: !0 });
				});
			});
		},
		cancel: f,
		invalidate() {
			i.value && !i.value.isCurrent() && f();
		},
		dispose() {
			f(), o = !0;
		},
		render() {
			let e = i.value;
			if (!e) return null;
			let r = Ct(e.title);
			return n("section", {
				key: e.id,
				role: "group",
				"aria-label": r,
				"data-unload-confirm": e.kind === "unload" ? e.owner : void 0,
				"data-confirmation": e.kind,
				ref: (e) => {
					c = e;
				},
				onKeydown: (t) => {
					t.key === "Escape" && (t.preventDefault(), d(e, !1, !0));
				}
			}, [n(u, { title: r }, { default: () => [
				n("p", Ct(e.message)),
				n(l, {
					"data-action": "confirm-" + e.kind,
					onClick: () => d(e, !0)
				}, () => Ct(e.confirmLabel)),
				n(l, {
					"data-action": "cancel-" + e.kind,
					"data-confirm-cancel": "",
					onClick: () => d(e, !1, !0)
				}, t)
			] })]);
		}
	};
}
//#endregion
//#region src/management-view.ts
var Tt = {
	key_missing: "keys.missing",
	key_unselected: "keys.unselected",
	environment_key_missing: "keys.envMissing",
	environment_key_invalid: "keys.envInvalid",
	environment_key_conflict: "keys.envConflict",
	managed_key_missing: "keys.managedMissing",
	managed_key_unreadable: "keys.managedUnreadable",
	managed_key_conflict: "keys.managedConflict",
	inventory_decryption_failed: "keys.decryptFailed",
	inventory_unknown: "keys.inventoryUnknown",
	operation_incomplete: "keys.incomplete",
	inventory_unavailable: "keys.inventoryUnavailable",
	manager_unavailable: "keys.storageUnavailable"
};
Tt.inventory_unknown = "keys.inventoryRetry", Tt.encryption_component_unavailable = "keys.encryptionUnavailable", Tt.unsafe_storage_layout = "keys.unsafeStorage";
function Et(e) {
	let t = /* @__PURE__ */ new Map();
	for (let n of e) {
		let e = n.field.group || "";
		t.has(e) || t.set(e, []), t.get(e).push(n);
	}
	return [...t].map(([e, t]) => ({
		group: e,
		items: t.sort((e, t) => (xt(e.field).order || 0) - (xt(t.field).order || 0))
	}));
}
function Dt(r, i = r.getElementById("management-root"), a = "settings") {
	let o = s(null), c = s(/* @__PURE__ */ new Map()), l = s(null), u = s([]), p = s([]), m = s({}), h = s(null), S = s(!1), w = s(null), T = s(0), E = () => {}, D = () => o.value ?? ve(m.value.locale) ?? "zh-CN", O = (e, t) => C(D(), e, t), k = (e) => e === "game_link/core" ? O("shell.global") : c.value.get(e) || O("settings.moduleFallback", { id: e }), A = wt(r, () => O("common.cancel")), j = () => {
		T.value++, E();
	}, M = (e, t) => n("button", {
		id: e,
		type: "button",
		disabled: !0
	}, t), N = (e) => !!(e.mode && e.mode.value !== "keep");
	function P(e) {
		let t = e.field, r = t.value_schema, i = xt(t, D()), a = `config-${encodeURIComponent(t.module_id)}-${encodeURIComponent(t.name)}`, o = Ze(t), s = () => e.inheritBaseline && !e.writePending && !e.baselineUnverified ? "keep" : "clear", c = () => {
			e.mode && (e.mode.value = Xe(t) && e.input?.value !== "" && o?.[Number(e.input?.value)] === null ? s() : "replace"), e.draftVersion++, j();
		};
		return n(f, {
			controlId: a,
			label: i.label || t.description || t.name,
			layout: "row",
			hint: e.problem ? void 0 : i.hint,
			error: e.problem ? O(e.problem) : void 0,
			hintId: a + "-hint",
			errorId: a + "-detail",
			class: "config-field",
			key: e.signature,
			"data-field": t.name,
			"data-owner": t.module_id,
			"data-group": t.group || "general",
			"data-width": i.width || ([
				"integer",
				"number",
				"boolean"
			].includes(r?.type || "") ? "short" : "long")
		}, { default: ({ controlAttrs: a }) => [
			n("input", {
				type: "hidden",
				"data-role": "mode",
				ref: (t) => {
					e.mode = t, e.mode && !e.mode.value && (e.mode.value = "keep");
				},
				onChange: () => {
					e.draftVersion++, j();
				}
			}),
			n(o ? "select" : "input", {
				...a,
				"data-role": "value",
				onInput: c,
				onChange: c,
				ref: (t) => {
					e.input = t;
				},
				...o ? {} : {
					type: i.input || (["integer", "number"].includes(r?.type || "") ? "number" : "text"),
					min: r?.minimum,
					max: r?.maximum,
					step: i.input === "time" ? 60 : r?.type === "integer" ? "1" : "any",
					maxlength: r?.maxLength
				}
			}, o ? [n("option", {
				value: "",
				disabled: !0
			}, O("settings.placeholder")), ...o.map((e, r) => n("option", { value: String(r) }, Ye(t) ? x(e, t.choices?.[r]?.label || String(e), D()) : i.optionLabels?.[String(e)] || t.choices?.[r]?.label || (i.booleanLabels && typeof e == "boolean" ? i.booleanLabels[String(e)] : String(e))))] : void 0),
			n("button", {
				type: "button",
				"data-action": "default",
				ref: (t) => {
					e.reset = t;
				},
				onClick: () => {
					if (!e.mode || !e.input || e.reset?.disabled) return;
					e.mode.value = i.reset === "replace-default" ? "replace" : s(), e.draftVersion++;
					let n = t.default;
					e.input.value = o ? String(o.findIndex((e) => e === n)) : n === null ? "" : String(n), j();
				}
			}, b("resetDefault", D()))
		] });
	}
	function F() {
		let e = l.value;
		if (!e?.visible) return null;
		let t = !e.enabled || e.busy || e.status?.state === "downloading" || e.status?.state === "checking";
		return n("section", {
			class: "global-font-panel",
			"data-font-settings": "",
			"aria-label": O("settings.font"),
			"aria-busy": String(e.busy)
		}, [
			n("h2", O("settings.font")),
			n(v, { id: "font-status" }, { default: () => e.progress || e.message || yt(e.status, D()) }),
			n("p", {
				class: "field-hint",
				id: "font-help"
			}, O("settings.fontHelp")),
			n(d, {}, { default: () => [
				n("button", {
					type: "button",
					"data-action": "font-refresh",
					disabled: !e.enabled || e.busy,
					onClick: e.refresh
				}, O("settings.fontRefresh")),
				n("button", {
					type: "button",
					"data-action": "font-retry",
					disabled: t || !e.status,
					onClick: e.retry
				}, O("settings.fontRetry")),
				n("label", { for: "font-upload" }, O("settings.fontUpload")),
				n("input", {
					id: "font-upload",
					type: "file",
					accept: ".otf",
					disabled: t || !e.status || !e.uploadAvailable,
					"aria-describedby": "font-help font-status",
					onChange: (t) => {
						let n = t.target, r = n.files?.[0] || null;
						n.value = "", e.upload(r);
					}
				})
			] }),
			e.status ? n("p", { class: "field-hint" }, [O("settings.fontFile") + e.status.filename + " ", vt(e.status) ? n("a", {
				href: vt(e.status),
				target: "_blank",
				rel: "noopener noreferrer"
			}, O("settings.fontDownload")) : null]) : null
		]);
	}
	let I = t({ setup() {
		return () => {
			T.value;
			let e = typeof m.value.isDark == "boolean" ? m.value.isDark : m.value.theme === "dark";
			return n(y, {
				theme: e ? "dark" : "light",
				locale: D(),
				styleMountTarget: i
			}, { default: () => n("section", { class: ["management", a === "settings" && (w.value === null || w.value === "game_link/core") ? "management-global" : ""] }, [
				i.id === "management-root" ? n("h1", O(a === "maintenance" ? "shell.maintenance" : "settings.heading")) : null,
				n("div", { class: "management-toolbar" }, [n(v, { id: "status" }), M("refresh", O("settings.refreshRevision"))]),
				a === "settings" ? n("section", {
					id: "fields",
					"aria-label": O("settings.ordinaryConfig")
				}, p.value.map((e) => {
					let t = e.controls.filter((e) => xt(e.field).advanced || e.field.editable === !1), r = e.controls.filter((e) => !t.includes(e));
					return n("section", {
						class: "card",
						key: e.target,
						"data-owner": e.target,
						hidden: w.value !== null && w.value !== e.target
					}, [
						...Et(r).map((e) => n(g, {
							title: St(e.group, D()),
							fieldset: !0,
							class: "config-group",
							"data-group": e.group || "general",
							key: e.group
						}, { default: () => e.items.map(P) })),
						t.length ? n("details", { class: "advanced-config" }, [n("summary", O("settings.advanced")), ...Et(t).map((e) => n(g, {
							title: St(e.group, D()),
							key: e.group
						}, { default: () => e.items.map(P) }))]) : null,
						n(d, { class: "ordinary-actions" }, { default: () => [
							n("button", {
								type: "button",
								"data-action": "save",
								disabled: !0,
								ref: (t) => {
									e.save = t;
								},
								onClick: e.onSave
							}, e.target === "game_link/core" ? O("settings.saveGlobal") : O("settings.saveOrdinary")),
							n("button", {
								type: "button",
								"data-action": "discard",
								ref: (t) => {
									e.discard = t;
								},
								onClick: () => e.onDiscard?.()
							}, e.target === "game_link/core" ? O("settings.discardGlobal") : O("settings.discardModule")),
							e.controls.some(N) ? n("span", {
								class: "dirty-indicator",
								role: "status"
							}, O("settings.ordinaryDirty")) : null
						] }),
						e.target === "game_link/core" ? F() : null
					]);
				})) : null,
				a === "settings" ? n(g, {
					title: O("keys.storage"),
					class: "master-key-panel",
					hidden: w.value !== null && w.value !== "game_link/core"
				}, { default: () => {
					let e = h.value, t = !(!e?.enabled || e.busy || e.state === "unknown" || e.reason === "encryption_component_unavailable" || e.source === "environment");
					if (!e) return [n(v, {
						id: "master-key-status",
						tone: "warning"
					}, { default: () => O("keys.unread") })];
					let r = () => [
						e.inventoryKnown ? n("p", {
							class: "field-hint",
							id: "master-key-reset-impact"
						}, O("keys.impact", {
							config: e.impact.reduce((e, t) => e + t.config_count, 0),
							grants: e.impact.reduce((e, t) => e + t.grant_count, 0)
						})) : n("p", {
							class: "field-hint",
							id: "master-key-reset-impact"
						}, O("keys.impactUnknown")),
						...(e.inventoryKnown ? e.impact : []).map((e) => n("p", {
							class: "field-hint",
							key: e.module_id
						}, O("keys.ownerImpact", {
							owner: k(e.module_id),
							config: e.config_count,
							grants: e.grant_count
						}))),
						n(d, {}, { default: () => [n("button", {
							id: "master-key-retry",
							type: "button",
							disabled: !e.enabled || e.busy,
							onClick: e.onRetry
						}, O("keys.recheck"))] }),
						n(_, {}, { default: () => [
							n("label", { for: "master-key-restore-input" }, O("keys.restoreInput")),
							n("input", {
								id: "master-key-restore-input",
								type: "password",
								autocomplete: "off",
								maxlength: 128,
								disabled: !e.enabled || e.busy,
								"data-role": "master-key-restore",
								onInput: e.onDraft
							}),
							n("button", {
								id: "master-key-restore",
								type: "button",
								disabled: !e.enabled || e.busy || e.state === "unknown" || e.reason === "encryption_component_unavailable",
								onClick: e.onRestore
							}, O("keys.restore"))
						] }),
						n("p", { class: "field-hint" }, O("keys.resetWarning")),
						n("label", {
							class: "ui-check-label",
							for: "master-key-reset-consent"
						}, [n("input", {
							id: "master-key-reset-consent",
							type: "checkbox",
							checked: S.value,
							disabled: !t,
							"aria-describedby": "master-key-reset-impact",
							onChange: (t) => {
								S.value = t.currentTarget.checked, e.onDraft();
							}
						}), n("span", O("keys.resetConsent"))]),
						n(d, {}, { default: () => [n("button", {
							id: "master-key-reset-cancel",
							type: "button",
							disabled: !S.value || e.busy,
							onClick: e.onCancelReset
						}, O("keys.cancelReset")), n("button", {
							id: "master-key-reset",
							type: "button",
							disabled: !t || !S.value,
							onClick: e.onReset
						}, O("keys.reset"))] })
					];
					return [
						n(v, {
							id: "master-key-status",
							tone: e.state === "ready" ? "success" : "warning"
						}, { default: () => e.state === "ready" ? O("keys.ready") : O("keys.actionNeeded", { reason: O(Tt[e.reason] || "keys.unknown") }) }),
						n(v, {
							id: "storage-security",
							tone: e.storageSecurity === "private" ? "success" : "warning"
						}, { default: () => ({
							private: O("keys.securityPassed"),
							legacy_review_required: O("keys.securityLegacy"),
							blocked: O("keys.securityBlocked")
						})[e.storageSecurity] || O("keys.securityUnknown") }),
						n("p", { class: "field-hint" }, O("keys.intro")),
						e.source === "environment" ? n(d, {}, { default: () => [n("button", {
							id: "master-key-adopt-environment",
							type: "button",
							disabled: !e.enabled || e.busy || !e.environmentMatches,
							onClick: e.onAdopt
						}, O("keys.adopt"))] }) : null,
						e.source === "managed" && e.environmentPresent ? n(v, { tone: e.environmentMatches ? "neutral" : "warning" }, { default: () => e.environmentMatches ? O("keys.managedSaved") : O("keys.envConflictRestart") }) : null,
						e.storageSecurity === "legacy_review_required" ? n("section", { "aria-label": O("keys.migrateLegacy") }, [
							n("p", { class: "field-hint" }, O("keys.migrationIntro")),
							n("button", {
								id: "storage-migration-plan",
								type: "button",
								disabled: !e.enabled || e.busy,
								onClick: e.onPlanMigration
							}, O("keys.readPlan")),
							e.migrationPlan ? n("p", O("keys.planFiles", { count: e.migrationPlan.file_count })) : null
						]) : null,
						e.state === "ready" ? n("details", { class: "advanced-config" }, [n("summary", O("keys.recovery")), ...r()]) : r(),
						e.state === "ready" ? null : n("details", { class: "advanced-config" }, [n("summary", O("keys.details")), n("p", { class: "field-hint" }, O("keys.statusDetails", {
							source: e.source,
							generation: e.generation,
							unknown: e.unknown,
							reason: e.reason
						}))])
					];
				} }) : null,
				a === "settings" && u.value.length ? n(g, { title: O("settings.legacy") }, { default: () => [n("p", { class: "field-hint" }, O("settings.legacyIntro")), ...u.value.map((e) => n("section", {
					"data-legacy-policy": e.policy_id,
					key: e.policy_id
				}, [n("p", k(e.target_owner) + " · " + ({
					migration_pending: O("settings.legacyPending"),
					already_configured: O("settings.legacyConfigured"),
					not_applicable: O("settings.legacyNotApplicable"),
					copied: O("settings.legacyCopied")
				}[e.status || ""] || O("settings.legacyUnread"))), n(d, {}, { default: () => [n("button", {
					type: "button",
					"data-action": "legacy-plan",
					disabled: !e.enabled || e.busy,
					onClick: e.plan
				}, O("settings.legacyInspect")), e.status === "migration_pending" ? n("button", {
					type: "button",
					"data-action": "legacy-execute",
					disabled: !e.enabled || e.busy,
					onClick: e.execute
				}, O("settings.legacyCopy")) : null] })]))] }) : null,
				A.render(),
				a === "maintenance" ? n(g, {
					title: O("settings.restrictedRecovery"),
					class: "maintenance-panel"
				}, { default: () => [n("p", O("settings.recoveryIntro")), M("recover", O("settings.recoveryRun"))] }) : null
			]) });
		};
	} }), L = e(I);
	return L.mount(i), {
		labels(e) {
			c.value = new Map(e);
		},
		legacy(e) {
			u.value = e;
		},
		confirm: A.ask,
		cancelConfirmation: () => A.cancel(),
		font(e) {
			l.value = e;
		},
		owner(e) {
			w.value = e;
		},
		drafts() {
			T.value++;
		},
		resetConfirmation() {
			S.value = !1;
		},
		masterKey(e) {
			h.value = e;
		},
		fields(e, t) {
			E = t, p.value = e;
		},
		context(e) {
			m.value = e || {};
		},
		setLocale(e) {
			o.value = e;
		},
		dispose() {
			A.dispose(), L.unmount();
		}
	};
}
//#endregion
//#region src/ui/notice.ts
function Ot(e, t) {
	let n = 0, r = null, i = () => {
		n++, r !== null && e.clearTimeout(r), r = null;
	};
	return {
		show(a, o = "error") {
			if (i(), t(a, o), o === "success") {
				let i = n;
				r = e.setTimeout(() => {
					i === n && (r = null, t("", "neutral"));
				}, 3500);
			}
		},
		clear() {
			i(), t("", "neutral");
		},
		cancel: i
	};
}
//#endregion
//#region src/management.js
var kt = (e) => [
	e?.code,
	e?.error_code,
	e?.message
].some((e) => [
	"admin_authorization_denied",
	"stale_context",
	"page_revoked",
	"asset_revoked"
].includes(e)) || [e?.status, e?.response?.status].some((e) => e === 401 || e === 403), At = /* @__PURE__ */ new Map([
	["原密钥格式无效，请输入标准 Base64 编码的 32 字节密钥；旧凭据未更改。", "manage.invalidOriginal"],
	["所填密钥与当前密钥不一致；旧凭据未更改，请核对后重试。", "manage.originalMismatch"],
	["所填密钥未能解开现有凭据；旧凭据未被替换，请核对原密钥后重试。", "manage.originalDecrypt"]
]), jt = /* @__PURE__ */ new Set([
	"theme",
	"isDark",
	"locale",
	"i18n",
	"displayName",
	"pageTitle"
]);
function Mt(e, t) {
	(!Qe(e) || !Object.hasOwn(e, "pluginName") || !Object.hasOwn(e, "pageName") || e.pluginName !== "astrbot_plugin_yomihime_game_link" || e.pageName !== t) && $("invalid_context");
	let n = Object.fromEntries(Object.entries(e).filter(([e]) => !jt.has(e)));
	it(n);
	let r = (e) => {
		if (typeof e == "number" && Object.is(e, -0) && $("invalid_context"), e && typeof e == "object") for (let t of Object.values(e)) r(t);
	};
	r(n);
	let i = (e) => Array.isArray(e) ? e.map(i) : Qe(e) ? Object.fromEntries(Object.keys(e).sort().map((t) => [t, i(e[t])])) : e;
	return JSON.stringify(i(n));
}
function Nt(e, t, n, { expectedPage: i = "00-game-link", container: a = e.getElementById("management-root"), scope: o = "settings", initiallySuspended: s = !1, beforeMaintenance: c = async (e) => !1, onDraftMutation: l = () => {}, onConfigurationSaved: u = () => {}, onConfigurationRead: d = (e) => {}, onCapabilities: f = (e, t = !1) => {} } = {}) {
	a || $("invalid_container");
	let p = (e) => Array.from(a.querySelectorAll("[id]")).find((t) => t.id === e) || null, m = null, h = null, g = null, _ = null, v = !1, y = !1, b = !0, x = 0, S = null, w = !1, T = null, E = null, D = Dt(e, a, o), O = /* @__PURE__ */ new Map(), k = /* @__PURE__ */ new Map(), A = p("status"), j = s, M = [], N = 0, P = /* @__PURE__ */ new Map(), F = null, I = "game_link/core", L = null, R, z = () => L ?? ve(R) ?? "zh-CN", B = (e) => C(z(), e), V = bt(t, n, (e) => D.font(e), () => ce(), () => {
		D.cancelConfirmation(), q();
	}, z), ee = "[[],[]]", te = ee, ne = null, H = Ot(n, (e, t) => {
		e || (ne = null), A.textContent = e, A.dataset.tone = t;
	}), U = (e, t = "error") => {
		ne = e, H.show(B(e), t);
	}, W = () => {
		ne && (A.textContent = B(ne));
	};
	function re() {
		let e = JSON.stringify([[...k].filter(([, e]) => e.mode && e.mode.value !== "keep").map(([e, t]) => [
			e,
			t.mode.value,
			t.input?.value
		])]);
		e !== te && (te = e, l()), D.drafts(), Y();
	}
	let G = (e) => !y && v && x === e, ie = (e) => e.readable && e.editable && lt(e), K = (e) => !e || e.disabled || e.getAttribute("aria-disabled") === "true";
	function q() {
		let e = p("master-key-restore-input");
		e && (e.value = ""), D.resetConfirmation();
	}
	function ae() {
		o === "settings" && D.masterKey(g ? {
			storageSecurity: g.storage_security || "unknown",
			environmentPresent: g.environment_present === !0,
			environmentMatches: g.environment_matches === !0,
			recoveryAction: g.recovery_action || null,
			inventoryKnown: g.unknown_count === 0 && g.inventory_digest.length === 64,
			migrationPlan: _,
			onAdopt: () => le("adopt-environment"),
			onPlanMigration: pe,
			state: g.state,
			reason: g.reason_code,
			source: g.source,
			generation: g.generation,
			unknown: g.unknown_count,
			impact: g.impact,
			enabled: !y && v && !j && !b && g.storage_security !== "blocked" && g.inventory_digest.length === 64 && g.unknown_count === 0,
			busy: E !== null,
			onDraft: () => l(),
			onRetry: () => le("retry"),
			onRestore: () => le("restore"),
			onReset: () => le("reset"),
			onCancelReset: () => {
				D.resetConfirmation(), l(), U("manage.resetCancelled", "success");
			}
		} : null);
	}
	function J(t, n) {
		t && (t.setAttribute("aria-disabled", String(n)), t.disabled = n && (y || !v || e.activeElement !== t));
	}
	function Y() {
		ae(), D.legacy(M.map((e) => ({
			...e,
			status: P.get(e.policy_id)?.status || null,
			enabled: !y && v && !j && !b,
			busy: E !== null,
			plan: () => ue(e),
			execute: () => de(e)
		})));
		let e = o === "settings" && (I === null || I === "game_link/core") && !!m?.fields.some((e) => e.module_id === "game_link/core" && e.group === "reply_style" && e.readable);
		V.sync(e, !y && v && !j && !b), J(p("refresh"), y || !v || E !== null);
		let t = !y && v && !j && !b && h !== null && Object.keys(h).length > 0 && E === null;
		J(p("recover"), !t || m.fields.some((e) => e.readable && !e.editable));
		for (let [e, n] of O) {
			let r = I === null || I === e;
			J(n.save, !t || !r || !m || !nt(m, e).some(ie)), n.discard && J(n.discard, !v || y || E !== null || !r);
		}
		for (let e of k.values()) {
			let t = !y && v && !j && (I === null || I === e.field.module_id) && ie(e.field);
			e.mode.disabled = !t, e.input.disabled = !t, e.reset && (e.reset.disabled = !t);
		}
	}
	let X = gt(t, G);
	function Z(e, t) {
		let n = Ze(e);
		return t === null && !Xe(e) ? "" : String(n ? n.findIndex((e) => e === t) : t);
	}
	function Q(e) {
		return {
			field: e,
			signature: JSON.stringify(e),
			draftVersion: 0,
			mode: null,
			input: null
		};
	}
	function oe(e) {
		let t = O.get(e).save;
		K(t) || ge(async (t) => {
			let n = Object.fromEntries(nt(m, e).map((e) => {
				let t = k.get(tt(e));
				return [e.name, {
					mode: t.mode.value,
					value: t.input.value,
					draftVersion: t.draftVersion
				}];
			})), r = dt(e, h[e].revision, n, m), i = r.updates.map((t) => k.get(JSON.stringify([e, t.field])));
			for (let e of i) e.writePending = !0, e.baselineUnverified = !0;
			try {
				await X("update", r, t), u();
				try {
					await he(t);
				} catch (e) {
					if (!G(t)) throw e;
					b = !0, $(kt(e) ? "write_ack_authorization_denied" : "write_ack_readback_unverified");
				}
				for (let [t, r] of Object.entries(n)) {
					if (r.mode === "keep") continue;
					let n = k.get(JSON.stringify([e, t])), i = h[e]?.fields[t];
					n && i && n.draftVersion === r.draftVersion && n.mode.value === r.mode && n.input.value === r.value && (n.mode.value = "keep", n.input.value = i.state === "valid" ? Z(n.field, i.value) : "");
				}
				re(), U("manage.saved", "success");
			} finally {
				for (let e of i) e.writePending = !1;
			}
		});
	}
	function se(e) {
		if (!y && v && E === null && h?.[e]) {
			for (let t of nt(m, e)) {
				let n = k.get(tt(t)), r = h[e].fields[t.name];
				n && n.mode && n.input && r && (n.draftVersion++, n.mode.value = "keep", n.input.value = r.state === "valid" ? Z(t, r.value) : "");
			}
			re(), U("manage.discarded", "success");
		}
	}
	function ce(e = "manage.accessLost", t = "error") {
		D.cancelConfirmation(), _ = null, x++, E = null, b = !0, g = null, V.invalidate(), q(), f(null), Y(), U(e, t);
	}
	function le(e) {
		if (j || ![
			"retry",
			"restore",
			"reset",
			"adopt-environment"
		].includes(e) || !g || b || E) return;
		let t = g, n = p("master-key-restore-input"), r = p("master-key-reset-consent"), i = e === "restore" ? n?.value : null;
		if (e === "restore" && (typeof i != "string" || !/^[A-Za-z0-9+/]{43}=$/.test(i))) {
			U("manage.enterOriginal");
			return;
		}
		if (e === "reset" && !r?.checked) {
			U("manage.confirmImpact");
			return;
		}
		let a = {
			expected_revision: t.revision,
			expected_generation: t.generation,
			inventory_digest: t.inventory_digest
		};
		e === "restore" && (a.encoded_key = i), e === "reset" && (a.confirmation = "RESET ENCRYPTED CREDENTIALS"), q(), ge(async (n) => {
			if ((!G(n) || g !== t) && $("stale_context"), e !== "retry" && !await D.confirm({
				kind: e === "reset" ? "key-reset" : e === "restore" ? "key-restore" : "key-adopt",
				title: e === "reset" ? () => B("manage.confirmReset") : e === "restore" ? () => B("manage.confirmRestore") : () => B("manage.confirmAdopt"),
				message: e === "reset" ? () => B("manage.resetEffect") : e === "restore" ? () => B("manage.restoreEffect") : () => B("manage.adoptEffect"),
				confirmLabel: () => B("manage.confirm"),
				isCurrent: () => G(n) && g === t && !j
			})) return;
			(!G(n) || g !== t || j) && $("stale_context");
			let r;
			try {
				r = await X("master-key-" + e, a, n);
			} catch (t) {
				if (!G(n)) throw t;
				if (e === "restore" && At.has(t?.message)) {
					U(At.get(t.message));
					return;
				}
				throw t;
			}
			try {
				await he(n);
			} catch (e) {
				if (!G(n)) throw e;
				b = !0, $(kt(e) ? "write_ack_authorization_denied" : "write_ack_readback_unverified");
			}
			(!g || g.revision !== r.revision || g.generation !== r.generation) && (b = !0, $("write_ack_readback_unverified")), U(r.ready ? "manage.keyReady" : "manage.keyRecorded", r.ready ? "success" : "warning");
		});
	}
	function ue(e) {
		if (j || E || b || !M.includes(e)) return;
		let t = N;
		ge(async (n) => {
			let r = await X("legacy-config-plan", { policy_id: e.policy_id }, n);
			t === N && P.set(e.policy_id, r);
		});
	}
	function de(e) {
		let t = P.get(e.policy_id), n = N;
		j || E || b || !t || t.status !== "migration_pending" || !M.includes(e) || ge(async (r) => {
			let i = () => G(r) && !j && N === n && P.get(e.policy_id) === t;
			if (!await D.confirm({
				kind: "legacy-config",
				owner: e.target_owner,
				title: () => B("manage.confirmLegacyCopy"),
				message: () => B("manage.legacyCopyEffect"),
				confirmLabel: () => B("manage.confirmCopy"),
				isCurrent: i
			}) || !i()) return;
			let a = await X("legacy-config-execute", {
				policy_id: e.policy_id,
				source_revision: t.source_revision,
				target_revision: t.target_revision,
				confirmed: !0
			}, r);
			i() && (P.set(e.policy_id, a), u());
		});
	}
	function fe(e) {
		if (!Array.isArray(e)) return;
		let t = e.map((e) => ({
			policy_id: e.policy_id,
			target_owner: e.target_owner
		}));
		JSON.stringify(t) !== JSON.stringify(M) && (N++, P.clear(), D.cancelConfirmation(), M = t, Y());
	}
	function pe() {
		j || E || b || g?.storage_security !== "legacy_review_required" || ge(async (e) => {
			_ = await X("master-key-migration-plan", {}, e), U("manage.planRead", "warning");
		});
	}
	async function me() {
		let e = [...new Set(m.fields.filter((e) => e.module_id === "game_link/core").map((e) => e.module_id))], t = new Set(m.fields.map(tt));
		for (let e of k.keys()) t.has(e) || k.delete(e);
		for (let t of O.keys()) e.includes(t) || O.delete(t);
		let n = [];
		for (let t of e) {
			let e = O.get(t);
			e || (e = {
				target: t,
				controls: [],
				save: null,
				discard: null,
				onSave: () => oe(t),
				onDiscard: () => se(t)
			}, O.set(t, e)), e.controls = [];
			for (let r of nt(m, t)) {
				let i = tt(r), a = JSON.stringify(r), o = k.get(i);
				(!o || o.signature !== a) && (o = Q(r), k.set(i, o)), o.baselineUnverified = !1;
				let s = r.readable ? h[t].fields[r.name] : null;
				o.inheritBaseline = !!(Xe(r) && s?.state === "valid" && s.value === null && s.present === !1 && s.source === "default"), o.problem = r.readable ? r.editable ? lt(r) ? s?.state === "invalid" ? "manage.invalidValue" : "" : "manage.unsupported" : "manage.readonly" : "manage.noAccess", lt(r) ? (!o.mode || o.mode.value === "keep") && n.push([
					o,
					s?.state === "valid" ? Z(r, s.value) : "",
					o.mode?.value,
					o.input?.value,
					o.draftVersion
				]) : n.push([
					o,
					s?.state === "valid" ? JSON.stringify(s.value) : "",
					o.mode?.value,
					o.input?.value,
					o.draftVersion
				]), e.controls.push(o);
			}
		}
		D.fields([...O.values()], re), await r();
		for (let [e, t, r, i, a] of n) e.input && e.draftVersion === a && (r === void 0 || e.mode.value === r && e.input.value === i) && (e.input.value = t);
		Y();
	}
	async function he(e) {
		_ = null, P.clear(), D.cancelConfirmation(), D.resetConfirmation(), b = !0, Y();
		let t = await X("catalog", {}, e), n = ct(await X("read", {}, e), t);
		if (G(e) || $("stale_context"), m = t, h = n, d(n), o === "settings") try {
			g = await X("master-key-status", {}, e);
		} catch (t) {
			throw G(e) && (g = null), t;
		}
		return b = !1, o === "settings" && await me(), Y(), G(e) || $("stale_context"), f([...new Set(m.fields.map((e) => e.module_id))], !0), {};
	}
	async function ge(e) {
		if (E || y || !v) return;
		let t = { generation: x };
		E = t, Y();
		try {
			await e(t.generation);
		} catch (e) {
			if (!G(t.generation)) return;
			e?.message === "revision_conflict" || e?.message === "配置版本冲突，请刷新并重新核对后修改。" ? (b = !0, U("manage.revisionChanged")) : e?.message === "select_changes" ? U("manage.selectChanges") : e?.message === "confirm_clear" ? U("manage.confirmClear") : e?.message === "write_ack_readback_unverified" ? (q(), U("manage.unverified", "warning")) : e?.message === "write_ack_authorization_denied" ? ce("manage.unverifiedAuth", "warning") : [
				"requires_stopped_host",
				"source_exclusivity_unproven",
				"offline_supervisor_unavailable"
			].includes(e?.code) || [
				"requires_stopped_host",
				"source_exclusivity_unproven",
				"offline_supervisor_unavailable"
			].includes(e?.message) ? (_ = null, U("manage.migrationUnsupported", "warning")) : e?.message === "invalid_config" ? U("manage.invalidInput") : kt(e) ? ce() : (q(), b = !0, U("manage.failure"));
		} finally {
			E === t && (E = null, Y());
		}
	}
	let _e = () => Object.fromEntries(Object.entries(h).map(([e, t]) => [e, t.revision]));
	p("refresh").addEventListener("click", () => !K(p("refresh")) && ge(async (e) => {
		await he(e), U("manage.refreshed", "success");
	}));
	for (let e of ["recover"]) p(e)?.addEventListener("click", () => !K(p(e)) && ge(async (t) => {
		if (await c({
			action: e,
			isCurrent: () => G(t)
		}) && G(t)) {
			await X(e, { expected_revisions: _e() }, t);
			try {
				await he(t);
			} catch (e) {
				if (!G(t)) throw e;
				b = !0, $(kt(e) ? "write_ack_authorization_denied" : "write_ack_readback_unverified");
			}
			u(), U("manage.recovered", "success");
		}
	}));
	function ye(t) {
		if (y) return;
		let n;
		try {
			n = Mt(t, i);
		} catch {
			D.cancelConfirmation(), _ = null, P.clear(), V.invalidate(), f(null), q(), w = !0, x++, v = !1, b = !0, E = null, S = null, m = null, h = null, g = null, D.fields([], re), D.masterKey(null), O.clear(), k.clear(), te = ee, Y(), U("manage.contextInvalid");
			return;
		}
		R = t.locale, D.context(t), e.documentElement.dataset.theme = t.isDark === !0 || t.theme === "dark" ? "dark" : "light", L === null && (e.documentElement.lang = z()), W(), w = !0, !(v && n === S) && (D.cancelConfirmation(), _ = null, P.clear(), V.invalidate(), H.clear(), f(null), q(), x++, S = n, v = !0, b = !0, E = null, m = null, h = null, g = null, D.fields([], re), D.masterKey(null), O.clear(), k.clear(), te = ee, Y(), ge(async (e) => {
			await he(e);
		}));
	}
	let be = () => !!p("master-key-restore-input")?.value, xe = () => [...k.values()].some((e) => e.mode?.value !== "keep") || be();
	function Se() {
		let e = [...new Set([...k.values()].filter((e) => (I === null || e.field.module_id === I) && ["replace", "clear"].includes(e.mode?.value)).map((e) => e.field.module_id))], t = [];
		return {
			ordinaryOwners: e,
			credentialOwners: t,
			requiresConfirmation: e.length > 0 || t.length > 0 || be()
		};
	}
	function Ce() {
		P.clear(), D.cancelConfirmation(), _ = null, j = !0, V.invalidate(), A.dataset.tone === "success" ? H.clear() : H.cancel();
		let t = e.activeElement;
		F = a.contains(t) && t?.id ? {
			id: t.id,
			start: t.selectionStart,
			end: t.selectionEnd
		} : null, q(), x++, E = null, b = !0, Y();
	}
	function we() {
		!y && v && (j = !1, ge(async (e) => {
			if (await he(e), F) {
				let e = p(F.id);
				if (e?.focus({ preventScroll: !0 }), e && F.start !== null && e.setSelectionRange) try {
					e.setSelectionRange(F.start, F.end);
				} catch {}
				F = null;
			}
		}));
	}
	function Te() {
		y || (D.cancelConfirmation(), _ = null, V.dispose(), H.cancel(), f(null), q(), y = !0, x++, v = !1, E = null, m = null, h = null, g = null, T?.(), Y());
	}
	return {
		start() {
			if (!t || typeof t.apiPost != "function" || typeof t.ready != "function" || typeof t.onContext != "function") {
				U("manage.openFromHost");
				return;
			}
			T = t.onContext(ye), Promise.resolve(t.ready()).then((e) => {
				w || ye(e);
			}).catch(() => {
				!w && !y && (v = !1, U("manage.sessionUnavailable"), Y());
			}), n?.addEventListener("pagehide", Te, { once: !0 });
		},
		setLocale(e) {
			L !== e && (L = e, D.setLocale(e), W());
		},
		setModuleLabels(e) {
			D.labels(e);
		},
		setLegacyPolicies: fe,
		close: Te,
		dirty: xe,
		navigationImpact: Se,
		suspend: Ce,
		resume: we,
		selectOwner() {
			I = "game_link/core", D.owner(I), Y();
		},
		dispose() {
			Te(), n?.removeEventListener("pagehide", Te), D.dispose();
		}
	};
}
//#endregion
//#region src/installation-management.ts
var Pt = /* @__PURE__ */ new Set([
	"active",
	"installed",
	"fallback",
	"cleanup_pending",
	"approval_required",
	"rejected",
	"failed",
	"preparing",
	"queued",
	"parked",
	"starting",
	"booting",
	"initializing",
	"ready",
	"quiet",
	"closed",
	"stopped"
]), Ft = (e) => typeof e == "string" && /^[a-z][a-z0-9_]{0,63}$/.test(e) ? e : "hot_update_failed", It = (e) => {
	let t = e instanceof Error ? e.message : "";
	return (/* @__PURE__ */ new Set([
		"invalid_response",
		"stale_generation",
		"admin_authorization_denied",
		"revision_conflict",
		"plan_changed",
		"hot_update_unavailable"
	])).has(t) ? t : "hot_update_failed";
}, Lt = (e) => !!e && typeof e == "object" && !Array.isArray(e);
function Rt(e, t, r, i, a) {
	let o = (e, t) => C(a(), e, t), c = s(null), u = s(null), d = s(""), m = s(""), h = s("preview"), g = s(!1), _ = s(""), v = s(""), y = 0, b = !1, x = (e, t) => !b && r() && y === e && t === i();
	function S() {
		y++, g.value = !1, u.value = null, c.value = null, _.value = "", v.value = "", t.cancel();
	}
	async function w(t, n, r) {
		let i = await e.apiPost("admin/module-hot-update-" + t, r === null ? n : {
			...n,
			core_epoch: r
		});
		if (!Lt(i)) throw Error("invalid_response");
		if (i.ok !== !0) throw Object.assign(Error(Ft(i.error?.code ?? i.reason_code)), { controllerCode: !0 });
		if (!Number.isSafeInteger(i.core_epoch) || i.core_epoch < 1 || r !== null && i.core_epoch !== r) throw Error("stale_generation");
		return i;
	}
	async function T() {
		if (!r() || g.value) return;
		t.cancel();
		let e = ++y, n = i();
		g.value = !0, u.value = null, c.value = null, _.value = "", v.value = "";
		try {
			let t = await w("bootstrap", {}, null);
			if (!x(e, n)) return;
			if (!Lt(t.core) || !Array.isArray(t.packages) || !Array.isArray(t.publishers) || !t.packages.every((e) => Lt(e) && typeof e.package_id == "string" && typeof e.state == "string")) throw Error("invalid_response");
			return c.value = t, e;
		} catch (t) {
			x(e, n) && (v.value = Lt(t) && t.controllerCode === !0 ? Ft(t.message) : It(t), _.value = "hotUpdate.failed");
		} finally {
			x(e, n) && (g.value = !1);
		}
	}
	async function E(e = d.value.trim()) {
		if (!r() || g.value || !c.value || !e) return;
		t.cancel();
		let n = ++y, a = i(), o = c.value.core_epoch;
		g.value = !0, u.value = null, _.value = "", v.value = "";
		try {
			let t = await w("inspect", { package_id: e }, o);
			if (!x(n, a)) return;
			if (t.package_id !== e || typeof t.plan_id != "string" || !/^[0-9a-f]{48}$/.test(t.plan_id) || !Number.isSafeInteger(t.grant_revision) || !Number.isSafeInteger(t.artifact_revision) || !Lt(t.permissions_delta)) throw Error("invalid_response");
			return u.value = Object.freeze(t), n;
		} catch (e) {
			x(n, a) && (v.value = Lt(e) && e.controllerCode === !0 ? Ft(e.message) : It(e), _.value = "hotUpdate.failed", v.value === "stale_generation" && (c.value = null));
		} finally {
			x(n, a) && (g.value = !1);
		}
	}
	async function D(e, n, a) {
		if (!r() || g.value || !c.value) return;
		let s = y, l = i(), d = c.value.core_epoch, f = u.value, p = () => x(s, l) && c.value?.core_epoch === d && u.value === f && !g.value;
		if (await t.ask({
			kind: "extension-install",
			title: () => o("hotUpdate.confirm"),
			message: () => o("hotUpdate.confirmReview", {
				action: o("hotUpdate." + e),
				review: JSON.stringify(a)
			}),
			confirmLabel: () => o("hotUpdate." + e),
			isCurrent: p
		}) && p()) {
			g.value = !0, u.value = null, _.value = "", v.value = "";
			try {
				if (await w(e, n, d), !x(s, l)) return;
				g.value = !1;
				let t = await T();
				if (t === void 0 || !x(t, l) || c.value?.core_epoch !== d || "package_id" in n && (t = await E(n.package_id), t === void 0 || !x(t, l) || c.value?.core_epoch !== d)) return;
				_.value = "hotUpdate.updated";
			} catch (e) {
				x(s, l) && (c.value = null, v.value = Lt(e) && e.controllerCode === !0 ? Ft(e.message) : It(e), _.value = "hotUpdate.failed");
			} finally {
				x(s, l) && (g.value = !1);
			}
		}
	}
	function O(e) {
		let t = u.value;
		t?.plan_id && D(e, {
			package_id: t.package_id,
			plan_id: t.plan_id,
			expected_revision: e === "package-approve" ? t.grant_revision : t.artifact_revision
		}, t);
	}
	let k = (e, t, i = !1) => n(l, {
		disabled: !r() || i,
		"aria-disabled": String(g.value || !r() || i),
		"aria-busy": String(g.value),
		onClick: () => {
			!g.value && r() && !i && t();
		}
	}, () => o("hotUpdate." + e)), A = (e, t) => t == null ? o("hotUpdate.unknown") : e === "ready" ? o(t === !0 ? "hotUpdate.readyYes" : "hotUpdate.readyNo") : ["state", "phase"].includes(e) && Pt.has(String(t)) ? o("hotUpdate.state." + t) : String(t), j = (e) => n("dl", { class: "hot-update-facts" }, [
		"installed_version",
		"installed_digest",
		"running_version",
		"running_digest",
		..."phase" in e ? ["phase", "ready"] : e.signature_state === "host_install" ? [
			"state",
			"reason_code",
			"operation_id"
		] : [
			"state",
			"reason_code",
			"grant_revision",
			"artifact_revision",
			"publisher_key_id",
			"operation_id"
		]
	].map((t) => n("div", { key: t }, [n("dt", o("hotUpdate." + t)), n("dd", { style: {
		overflowWrap: "anywhere",
		marginInlineStart: "1rem"
	} }, A(t, e[t]))]))), M = (e, r, i, a) => n(f, {
		controlId: e,
		label: o(r)
	}, { default: ({ controlAttrs: e }) => n("input", {
		...e,
		value: i,
		disabled: g.value,
		maxlength: 1024,
		onInput: (e) => {
			y++, u.value = null, t.cancel(), a(e.target.value);
		}
	}) });
	function N(e) {
		let t = e.signature_state === "host_install", r = o(t ? "hotUpdate.packageInspection" : "hotUpdate.review"), i = e.permissions_delta, a = t && Lt(i) ? i.added : i;
		return n("section", { "aria-label": r }, [
			n("h3", r + " · " + e.package_id),
			j(e),
			n("p", t ? o("hotUpdate.hostInstall") : o("hotUpdate.signature") + " · " + e.signature_state),
			t ? n("h4", o("hotUpdate.declaredPermissions")) : null,
			n("pre", { style: {
				whiteSpace: "pre-wrap",
				overflowWrap: "anywhere",
				maxHeight: "28rem",
				overflow: "auto"
			} }, JSON.stringify(a, null, 2)),
			n("div", { class: "module-management-actions" }, [...t ? [] : [
				k("package-approve", () => O("package-approve"), !["unsigned", "verified"].includes(e.signature_state || "")),
				k("artifact-approve", () => O("artifact-approve"), e.signature_state !== "unsigned" || !e.grant_revision),
				k("package-revoke", () => void D("package-revoke", {
					package_id: e.package_id,
					expected_revision: e.grant_revision
				}, e), !e.grant_revision),
				k("artifact-revoke", () => void D("artifact-revoke", {
					package_id: e.package_id,
					artifact_digest: e.installed_digest,
					expected_revision: e.artifact_revision
				}, e), !e.artifact_revision)
			], k("retry", () => void D("retry", { package_id: e.package_id }, e))])
		]);
	}
	return {
		invalidate: S,
		dispose() {
			S(), b = !0;
		},
		refresh: T,
		inspect: E,
		mutate: D,
		render() {
			return n("details", {
				class: "extension-installation-management",
				onToggle: (e) => {
					e.currentTarget.open && !c.value && !g.value && T();
				}
			}, [
				n("summary", o("hotUpdate.heading")),
				n("p", o("hotUpdate.help")),
				k("refresh", () => void T()),
				_.value ? n("p", { role: "status" }, [o(_.value), v.value ? " · " + v.value : ""]) : null,
				c.value ? n("section", { "aria-label": "Core" }, [n("h3", "Core"), j(c.value.core)]) : null,
				...(c.value?.packages || []).map((e) => n("section", {
					key: e.package_id,
					"data-package-id": e.package_id
				}, [
					n("h3", e.package_id),
					j(e),
					e.state === "fallback" || e.state === "cleanup_pending" ? n("p", o(e.state === "fallback" ? "hotUpdate.fallbackHelp" : "hotUpdate.cleanupHelp")) : null,
					k("inspect", () => void E(e.package_id))
				])),
				n(p, null, { default: () => [M("hot-update-package", "installation.packageId", d.value, (e) => d.value = e)] }),
				k("inspect", () => void E(), !c.value || !d.value.trim()),
				u.value ? N(u.value) : null,
				n("details", { class: "legacy-publisher-management" }, [
					n("summary", o("hotUpdate.legacy")),
					n("h3", o("hotUpdate.publishers")),
					n("p", o("hotUpdate.publisherHelp")),
					n(p, null, { default: () => [M("hot-update-public-key", "hotUpdate.publicKey", m.value, (e) => m.value = e), M("hot-update-channels", "hotUpdate.channels", h.value, (e) => h.value = e)] }),
					k("publisher-enroll", () => {
						let e = c.value?.publishers.find((e) => e.public_key_base64 === m.value.trim());
						D("publisher-enroll", {
							public_key_base64: m.value.trim(),
							channels: h.value.split(",").map((e) => e.trim()).filter(Boolean),
							expected_revision: e?.revision ?? 0
						}, {
							public_key_base64: m.value.trim(),
							channels: h.value
						});
					}, !c.value || !m.value.trim() || !h.value.trim()),
					...(c.value?.publishers || []).map((e) => n("section", { key: e.key_id }, [n("p", { style: { overflowWrap: "anywhere" } }, e.key_id + " · " + e.public_key_base64 + " · " + e.channels.join(", ") + " · " + o(e.revoked ? "hotUpdate.revoked" : "hotUpdate.enrolled")), k("publisher-revoke", () => void D("publisher-revoke", {
						key_id: e.key_id,
						expected_revision: e.revision
					}, e), e.revoked)]))
				])
			]);
		}
	};
}
//#endregion
//#region src/module-management.ts
var zt = /* @__PURE__ */ new Set([
	"active",
	"stopped",
	"failed",
	"unloaded",
	"discovered",
	"starting",
	"stopping"
]);
function Bt(r, i, a, o, u, d = () => !0, f, p = () => "", m) {
	let h = s([]), g = s(null), _ = () => g.value ?? (typeof M.value.locale == "string" ? M.value.locale : "zh-CN"), v = (e, t) => C(_(), e, t), b = () => H(x.value.filter((e) => F.value === null || e.module_id === F.value).map((e) => ({
		...h.value.find((t) => t.module_id === e.module_id),
		module_id: e.module_id,
		row: e
	})), _()), x = s([]), S = s(""), w = s("neutral"), T = s(!1), E = s(!0), D = Ot(a, (e, t) => {
		S.value = e, w.value = t;
	}), O = s(/* @__PURE__ */ new Set()), k = s(!0), A = f ?? wt(r.ownerDocument, () => v("modules.confirm.cancel")), j = s(null), M = s({}), N = s(/* @__PURE__ */ new Map()), P = s({}), F = s(null), I = !1, L = !1, R = 0, z = "", B = 0, V = 0, ee, te = 0, ne = !0, U = !1, W = !1, G = null, ie = (e) => typeof e == "object" && !!e && !Array.isArray(e), K = (e) => !I && L && e === R, q = Rt(i, A, () => !I && L && k.value && F.value === null, () => R, _);
	function ae(e = !0) {
		te++, ne = !0, U = !1, P.value = {}, e && W && J();
	}
	function J(e = !1) {
		if (G) return G;
		if (!m || !L || I || !ne || U || !e && (!W || T.value)) return Promise.resolve();
		let t = R, n = te;
		return U = !0, G = (async () => {
			try {
				let e = m.catalog(await i.apiPost("admin/catalog", {}));
				if (!K(t) || n !== te) return;
				O.value = new Set(e.fields.map((e) => e.module_id));
				let r = m.snapshot(await i.apiPost("admin/read", {}), e);
				if (!K(t) || n !== te) return;
				let a = {};
				for (let t of x.value) {
					let n = e.fields.filter((e) => e.module_id === t.module_id), i = n.filter((e) => e.readable), o = r[t.module_id];
					a[t.module_id] = n.length ? i.length ? i.some((e) => o?.fields[e.name]?.state === "invalid") ? "modules.configuration.invalid" : !o || i.some((e) => o.fields[e.name]?.state !== "valid") ? "modules.configuration.unverified" : n.some((e) => !e.readable) ? "modules.configuration.partial" : i.some((e) => !e.editable) ? "modules.configuration.readonly" : "modules.configuration.valid" : "modules.configuration.denied" : "modules.configuration.none";
				}
				P.value = a, ne = !1;
			} catch {
				K(t) && n === te && (P.value = {});
			}
		})().finally(() => {
			G = null, W && ne && !U && J();
		}), G;
	}
	function Y(e) {
		if (!ie(e) || Object.keys(e).sort().join(",") !== "modules,registry_revision" || !Number.isSafeInteger(e.registry_revision) || !Array.isArray(e.modules) || e.modules.length > 128) throw Error("invalid_modules");
		let t = /* @__PURE__ */ new Set();
		for (let n of e.modules) {
			if (!ie(n) || Object.keys(n).sort().join(",") !== "enabled,epoch,health,lifecycle,module_id,reason_code,registry_revision" || typeof n.module_id != "string" || !/^[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*\/[a-z][a-z0-9_]*(?:[.-][a-z0-9_]+)*$/.test(n.module_id) || t.has(n.module_id) || typeof n.enabled != "boolean" || !Number.isSafeInteger(n.epoch) || !Number.isSafeInteger(n.registry_revision) || typeof n.lifecycle != "string" || typeof n.health != "string" || n.reason_code !== null && typeof n.reason_code != "string") throw Error("invalid_modules");
			t.add(n.module_id);
		}
		return e;
	}
	async function X(e = !1) {
		if (!L || I || T.value) return;
		A.cancel(), j.value = null;
		let t = R;
		T.value = !0, E.value = !0, ae(!1);
		try {
			let n = Y(await i.apiPost("admin/modules", {}));
			if (!K(t)) return !1;
			if (x.value = n.modules, B = n.registry_revision, E.value = !1, m) {
				if (await J(!0), !K(t)) return !1;
				N.value = m.labels();
			}
			return e ? D.show("modules.notice.refreshed", "success") : w.value === "error" && D.clear(), !0;
		} catch {
			return K(t) && (E.value = !0, D.show("modules.notice.readFailed")), !1;
		} finally {
			K(t) && (T.value = !1, W && ne && !U && J());
		}
	}
	async function Z(e, t) {
		if (!K(R) || T.value || E.value || j.value || !x.value.includes(e)) return;
		let n = R, r = B, a = p(), o = ++V;
		j.value = o;
		let s = () => K(n) && !T.value && !E.value && B === r && p() === a && x.value.includes(e), c = () => j.value === o && s();
		try {
			if (!await d({
				owner: e.module_id,
				action: t,
				revision: r,
				isCurrent: c,
				canRestoreFocus: s
			}) || !c() || t === "unload" && !await A.ask({
				kind: "unload",
				owner: e.module_id,
				title: () => v("modules.confirm.unload", { owner: N.value.get(e.module_id) || v("modules.confirm.unknownOwner") }),
				message: () => v("modules.confirm.unloadEffect", { revision: r }),
				confirmLabel: () => v("modules.confirm.unloadButton"),
				isCurrent: c,
				canRestoreFocus: s
			}) || !c()) return;
		} finally {
			j.value === o && (j.value = null);
		}
		if (K(n) && !T.value && !E.value && B === r && p() === a && x.value.includes(e)) {
			T.value = !0, E.value = !0;
			try {
				let a = {
					module_id: e.module_id,
					expected_registry_revision: r,
					...t === "unload" ? {} : { enabled: t === "enable" }
				}, o = await i.apiPost(t === "unload" ? "admin/module-unload" : "admin/module-enabled", a);
				if (!K(n)) return;
				if (!ie(o) || o.module_id !== e.module_id || !Number.isSafeInteger(o.registry_revision) || t === "unload" && (o.state !== "unloaded" || o.data_retained !== !0 || o.reopen_required !== !0)) throw Error("operation_unavailable");
				T.value = !1;
				let s = await X();
				if (!K(n)) return;
				if (!s) {
					D.show("modules.notice.unverified", "warning");
					return;
				}
				u(), K(n) && D.show(t === "enable" ? "modules.notice.enabled" : t === "unload" ? "modules.notice.unloaded" : "modules.notice.disabled", "warning");
			} catch (e) {
				K(n) && (D.show(e?.message === "revision_conflict" ? "modules.notice.conflict" : t === "enable" ? "modules.notice.enableUnknown" : t === "disable" ? "modules.notice.disableUnknown" : "modules.notice.unloadUnknown"), E.value = !0);
			} finally {
				K(n) && (T.value = !1);
			}
		}
	}
	let Q = e(t({ setup() {
		return () => n(y, {
			theme: typeof M.value.isDark == "boolean" ? M.value.isDark ? "dark" : "light" : M.value.theme === "dark" ? "dark" : "light",
			locale: _(),
			styleMountTarget: r
		}, { default: () => k.value ? n("section", {
			class: "module-management",
			"aria-label": v("modules.title")
		}, [
			S.value ? n(c, {
				class: "module-management-notice",
				type: w.value === "error" ? "error" : w.value === "warning" ? "warning" : w.value === "success" ? "success" : "info",
				showIcon: !1
			}, { default: () => v(S.value) }) : null,
			n("div", { class: "module-management-toolbar" }, [n(l, {
				disabled: T.value || !L,
				onClick: () => X(!0)
			}, () => T.value ? v("modules.busy") : v("modules.refresh"))]),
			F.value === null ? q.render() : null,
			!x.value.length && !E.value ? n("p", v("modules.empty")) : null,
			...b().map((e) => n("section", {
				class: "module-management-group",
				key: e.key,
				"aria-label": e.title
			}, [F.value ? null : n("h2", { class: "module-management-group-title" }, e.title), ...e.modules.map(({ row: e }) => n("section", {
				class: "module-management-row",
				key: e.module_id,
				"data-module-owner": e.module_id
			}, [n("div", { class: "module-management-info" }, [n("div", { class: "module-management-identity" }, [F.value ? null : n("h3", N.value.get(e.module_id) || e.module_id), n("p", { class: "module-status" }, `${v(e.enabled ? "modules.enabled" : "modules.disabled")} · ${v(`modules.lifecycle.${zt.has(e.lifecycle) ? e.lifecycle : "unknown"}`)}`)]), n("div", { class: "module-management-metadata" }, [m ? n("p", { class: "config-readiness" }, v(P.value[e.module_id] || "modules.configuration.unverified")) : null, e.reason_code ? n("p", {
				class: "module-management-warning",
				role: "status"
			}, e.reason_code === "health_unknown" ? v("modules.healthUnknown") : v("modules.healthCheck")) : null])]), n("div", { class: "module-management-actions" }, [m && (O.value.has(e.module_id) || m.hasSettings?.(e.module_id)) ? n(l, { onClick: () => m.onSettings(e.module_id) }, () => v("modules.openSettings")) : null, ...[
				"enable",
				"disable",
				"unload"
			].map((t) => n(l, {
				disabled: T.value || j.value !== null || E.value || !L || t === "enable" && e.enabled || t === "disable" && !e.enabled,
				onClick: () => Z(e, t)
			}, () => v(`modules.action.${t}`)))])]))])),
			f ? null : A.render(),
			n("details", { class: "technical-details" }, [
				n("summary", v("modules.advanced")),
				n("p", v("modules.advancedEffect")),
				...x.value.map((e) => n("p", v("modules.technicalRow", {
					owner: e.module_id,
					lifecycle: e.lifecycle,
					health: e.health,
					revision: B
				}))),
				n("p", { "data-reopen-guidance": "" }, v("modules.reopen"))
			])
		]) : null });
	} }));
	Q.mount(r);
	function oe(e) {
		if (I) return;
		M.value = ie(e) ? e : {};
		let t = "";
		try {
			if (!ie(e) || e.pluginName !== "astrbot_plugin_yomihime_game_link" || e.pageName !== o) throw Error();
			t = re(e);
		} catch {
			q.invalidate(), A.cancel(), j.value = null, L = !1, R++, x.value = [], T.value = !1, E.value = !0, D.show("modules.notice.invalidContext");
			return;
		}
		L && t === z || (q.invalidate(), D.clear(), A.cancel(), j.value = null, R++, z = t, L = !0, x.value = [], T.value = !1, X());
	}
	return {
		start() {
			ee = i.onContext(oe), Promise.resolve(i.ready()).then(oe).catch(() => {
				I || D.show("modules.notice.hostUnavailable");
			});
		},
		refresh: X,
		invalidateConfiguration: ae,
		setRenderVisible(e) {
			k.value !== e && (q.invalidate(), A.cancel()), k.value = e;
		},
		setHomeVisible(e) {
			let t = e && !W;
			W = e, t && J();
		},
		selectOwner(e) {
			F.value !== e && q.invalidate(), F.value = e;
		},
		presentationCatalog(e) {
			h.value = e;
		},
		presentationLabels(e) {
			N.value = e;
		},
		setLocale(e) {
			g.value = e;
		},
		cancelConfirmation() {
			A.cancel(), j.value = null;
		},
		dispose() {
			q.dispose(), D.cancel(), A.cancel(), j.value = null, f || A.dispose(), I = !0, R++, L = !1, ee?.(), Q.unmount();
		}
	};
}
//#endregion
//#region src/main.ts
var { loadPage: Vt, sharedRuntimeUrl: Ht } = S, Ut = Reflect.get(S, "loadPresentation"), Wt = t({ setup() {
	let e = o(0), t = o(null), r = o(null), s = o(null), c = o(null), u = o(null), d = o(!1), f = null, p = null, _ = null, b = null, x = !1, S = null, w = document.documentElement.dataset.pageName || "00-game-link", T = () => p?.state.locale ?? "zh-CN", E = (e, t) => C(T(), e, t), D = wt(document, () => E("common.cancel")), O = window.location.hash, k = "", A = 0, j = "", M = !1, N = 0, P = 0, F = !1, I, L = He(document, Vt, 8e3, {
		bridge: window.AstrBotPluginView,
		runtimeUrl: Ht
	}, Ut), R = qe(L, () => {
		e.value++;
	}, (e) => p?.canExecuteModule(e) === !0), z = /* @__PURE__ */ new Map(), B = !1, ee = (e) => !F && M && !B && p?.canExecuteModule(e) === !0;
	function te(e, t) {
		let n = z.get(e.module_id);
		if (n?.value && ee(e) && n.identity === ze(e, j)) return we(n.value, T(), t);
	}
	function ne(e) {
		let t = te(e, "catalog.summary") ?? e.display?.summary;
		return t ? n("p", { class: "workspace-module-summary" }, t) : null;
	}
	let U = (e, t) => te(e, De(t.route_id)) ?? t.title;
	function W() {
		let t = p?.state, n = t?.catalog?.modules || [];
		for (let [e, t] of z) {
			let r = n.find((t) => t.module_id === e);
			(!r || !ee(r) || t.identity !== ze(r, j)) && (t.cancel.abort(), z.delete(e));
		}
		if (!(!t || t.busy || t.stale)) for (let r of n) {
			if (!t.home && t.moduleOwner !== r.module_id || !ee(r) || z.has(r.module_id) || !Be(r)) continue;
			let n = {
				identity: ze(r, j),
				cancel: new AbortController(),
				value: null
			};
			z.set(r.module_id, n), L.moduleCopy(r, n.cancel.signal).then((t) => {
				t && z.get(r.module_id) === n && ee(r) && n.identity === ze(r, j) && (n.value = t, e.value++);
			});
		}
	}
	function G() {
		let e = p?.state;
		R.sync(B || !M ? [] : e?.catalog?.modules || [], {
			theme: e?.theme || "light",
			locale: e?.locale || "zh-CN",
			available: M && !e?.busy && !e?.stale,
			boundary: j
		}, !!(e?.home && M && !B));
	}
	function ie(e) {
		let t = R.view(e.module_id);
		return n("span", {
			class: "workspace-emblem workspace-emblem-frame",
			style: t?.appearance.cssVars,
			"aria-hidden": "true"
		}, [t?.url ? n(m, {
			class: "workspace-emblem-resource",
			hidden: t.shown,
			style: { maskImage: `url("${t.url}")` }
		}) : n("span", "✦"), n("span", {
			class: "workspace-emblem-effect",
			ref: t?.bind,
			hidden: !t?.shown
		})]);
	}
	let K = (e) => e === "game_link/core" ? E("shell.global") : V(p?.state.catalog?.modules || [], p?.state.locale || "zh-CN").get(e) || E("shell.currentModule"), q = () => JSON.stringify([
		A,
		j,
		M,
		N,
		d.value,
		p?.state.home,
		p?.state.settings,
		p?.state.settingsOwner,
		p?.state.selected,
		p?.state.catalog?.catalog_revision,
		p?.state.busy,
		p?.state.stale,
		p?.navigationImpact(),
		window.location.hash
	]), ae = () => {
		let e = p?.state.settings ? _?.navigationImpact() : null, t = p?.navigationImpact();
		return {
			ordinaryOwners: [...e?.ordinaryOwners || [], ...t?.ordinary ? [t.owner] : []],
			credentialOwners: [...e?.credentialOwners || [], ...t?.credentials ? [t.owner] : []],
			pending: t?.pending || !1,
			blocked: t?.blocked || !1,
			requiresConfirmation: !!(e?.requiresConfirmation || t?.ordinary || t?.credentials || t?.pending)
		};
	}, J = () => {
		(f || d.value) && (D.cancel(), f?.dispose(), f = null, d.value = !1);
	}, Y = () => {
		!f && u.value && M && (d.value = !0, f = Nt(document, window.AstrBotPluginView, window, {
			expectedPage: w,
			container: u.value,
			scope: "maintenance",
			onDraftMutation: Q,
			onConfigurationSaved: () => {
				_?.resume(), b?.invalidateConfiguration();
			},
			beforeMaintenance: (e) => {
				let t = q();
				return D.ask({
					kind: "maintenance",
					title: () => E("shell.confirmMaintenance"),
					message: () => (_?.dirty() ? E("shell.maintenanceDraft") : "") + E("shell.maintenanceScope"),
					confirmLabel: () => E("shell.maintenanceAccept"),
					isCurrent: () => M && !F && d.value && t === q() && e.isCurrent()
				});
			}
		}), f.setLocale(T()), f.start());
	}, X = async (e) => {
		let t = ++P, n = q();
		D.cancel();
		let r = () => !F && M && t === P && n === q(), i = ae();
		if (i.blocked) {
			p?.refuseNavigation();
			return;
		}
		if (i.requiresConfirmation) {
			let e = (e) => {
				let t = V(p?.state.catalog?.modules || [], T());
				return e.map((e) => e === "game_link/core" ? E("shell.global") : t.get(e) || e).join(T() === "en-US" ? ", " : "、");
			};
			if (!await D.ask({
				kind: "navigation",
				title: () => E("shell.confirmLeave"),
				message: () => [
					i.ordinaryOwners.length ? E("shell.keepOrdinary", { owners: e(i.ordinaryOwners) }) : "",
					i.credentialOwners.length ? E("shell.clearCredentialDraft", { owners: e(i.credentialOwners) }) : "",
					i.pending ? E("shell.leavePending") : ""
				].join(""),
				confirmLabel: () => E("shell.leaveAccept"),
				isCurrent: r
			})) return;
		}
		r() && (J(), e(), O = window.location.hash);
	}, Z = (e) => {
		let t = window.location.hash;
		if (t === k) {
			k = "", O = t;
			return;
		}
		if (t === O) return;
		let n = ae();
		if (n.blocked) {
			e.stopImmediatePropagation(), window.history.replaceState(null, "", O || "#/"), D.cancel(), p?.refuseNavigation();
			return;
		}
		if (n.requiresConfirmation) {
			e.stopImmediatePropagation(), window.history.replaceState(null, "", O || "#/"), X(() => {
				k = t, window.location.hash = t;
			});
			return;
		}
		D.cancel(), J(), O = t;
	}, Q = () => {
		N++, D.cancel(), b?.cancelConfirmation();
	};
	function oe() {
		G(), W(), D.invalidate(), e.value++;
		let t = p?.state.settings || !1, n = !!p?.state.modules;
		n || J(), p?.state.catalog && !b && c.value && (b = Bt(c.value, window.AstrBotPluginView, window, w, () => {
			p?.refresh(), _?.resume();
		}, (e) => {
			let t = q(), n = ae();
			return n.blocked ? (p?.refuseNavigation(), !1) : !_?.dirty() && !n.requiresConfirmation || D.ask({
				kind: "module-draft",
				owner: e.owner,
				title: () => E("shell.confirmModuleOperation", { module: K(e.owner) }),
				message: () => E("shell.moduleDraft", {
					credentials: n.credentialOwners.length ? E("shell.moduleCredentialDraft") : "",
					pending: n.pending ? E("shell.modulePending") : "",
					revision: e.revision
				}),
				confirmLabel: () => E("shell.keepDraft"),
				isCurrent: () => t === q() && e.isCurrent(),
				canRestoreFocus: () => t === q() && e.canRestoreFocus()
			});
		}, D, q, {
			hasSettings: (e) => !!p?.state.catalog?.modules?.find((t) => t.module_id === e)?.pages.some((e) => e.role === "config"),
			onSettings: (e) => void X(() => p?.selectSettings(e)),
			labels: () => V(p?.state.catalog?.modules || [], p?.state.locale || "zh-CN"),
			catalog: st,
			snapshot: ct
		}), b.start()), b?.setLocale(T()), _?.setLocale(T()), f?.setLocale(T()), b?.setRenderVisible(n), b?.presentationCatalog(p?.state.catalog?.modules || []), b?.presentationLabels(V(p?.state.catalog?.modules || [], p?.state.locale || "zh-CN")), b?.setHomeVisible(!!p?.state.modules), b?.selectOwner(p?.state.moduleOwner || null), p?.state.catalog && t && !_ && s.value && c.value ? (_ = Nt(document, window.AstrBotPluginView, window, {
			expectedPage: w,
			container: s.value,
			initiallySuspended: !t,
			onDraftMutation: Q,
			onConfigurationSaved: () => b?.invalidateConfiguration(),
			onConfigurationRead: (e) => p?.applyLanguageSnapshot(e)
		}), _.setLocale(T()), _.start()) : t && !x ? _?.resume() : t && x && S !== p?.state.settingsOwner ? (_?.suspend(), _?.resume()) : !t && x && _?.suspend(), S = p?.state.settingsOwner || null, t && _?.selectOwner(), _?.setModuleLabels(V(p?.state.catalog?.modules || [], p?.state.locale || "zh-CN")), _?.setLegacyPolicies(p?.state.catalog?.legacy_config_policies || []), x = t;
	}
	return a(() => {
		I = window.AstrBotPluginView?.onContext((t) => {
			let n = "";
			try {
				if (t.pluginName !== "astrbot_plugin_yomihime_game_link" || t.pageName !== w) throw Error();
				n = re(t);
			} catch {
				M = !1, A++, B = !0, R.revoke(), e.value++, D.cancel(), b?.cancelConfirmation();
				return;
			}
			n !== j && (j && (B = !0, R.revoke(), e.value++), A++, j = n, D.cancel(), b?.cancelConfirmation()), M = !0;
		}), window.addEventListener("hashchange", Z), p = Ge({
			bridge: window.AstrBotPluginView,
			container: t.value,
			window,
			loadPage: Vt,
			runtimeUrl: Ht,
			expectedPage: "00-game-link",
			confirmClear: (e, t, n, r) => D.ask({
				kind: "credential-clear",
				owner: e,
				title: () => E("shell.confirmCredentialClear"),
				message: () => E("shell.clearCredentialWarning", {
					owner: K(e),
					revision: n
				}),
				confirmLabel: () => E("shell.clearAccept"),
				isCurrent: r
			}),
			changed: oe
		}), p.start();
	}), i(() => {
		F = !0, A++;
		for (let e of z.values()) e.cancel.abort();
		z.clear(), R.close(), J(), D.dispose(), I?.(), window.removeEventListener("hashchange", Z), _?.dispose(), b?.dispose(), p?.dispose();
	}), () => {
		e.value;
		let i = p?.state, a = p?.selected(), o = H(i?.catalog?.modules || [], i?.locale || "zh-CN").flatMap((e) => e.modules), f = V(o, i?.locale || "zh-CN"), m = (e) => f.get(e) || E("shell.currentModule"), _ = i?.busy || !1, x = i?.home ?? !0, S = o.find((e) => e.module_id === i?.moduleOwner), C = !!(S && i?.moduleSection === "home"), w = !!(S && i?.moduleSection === "queries"), O = (e) => (t) => {
			t.preventDefault(), X(e);
		}, k = (e, t, r, i, a) => n("a", {
			href: t,
			"aria-current": r ? "page" : void 0,
			"aria-describedby": a,
			onClick: O(i)
		}, e), A = S ? i?.moduleSection === "config" ? E("shell.businessSettings") : m(S.module_id) : i?.settings ? E("shell.global") : i?.modules ? E("shell.moduleManagement") : E(x ? "shell.workspace" : "shell.pageUnavailable"), j = (e) => n("svg", {
			class: "shell-icon",
			viewBox: "0 0 24 24",
			fill: "none",
			stroke: "currentColor",
			"stroke-width": 1.5,
			"stroke-linecap": "round",
			"stroke-linejoin": "round",
			"aria-hidden": "true"
		}, [n("path", { d: {
			home: "M3 10 12 3l9 7v11h-6v-8H9v8H3Z",
			grid: "M3 3h7v7H3Zm11 0h7v7h-7ZM3 14h7v7H3Zm11 0h7v7h-7Z",
			game: "M7 7h10c3 0 5 10 3 11-2 1-4-3-5-3H9c-1 0-3 4-5 3-2-1 0-11 3-11Zm0 3v4m-2-2h4m7-1h.01m2 3h.01",
			settings: "M9 3h6l1 3 3 1 2 5-2 5-3 1-1 3H9l-1-3-3-1-2-5 2-5 3-1Zm3 5a4 4 0 1 0 0 8 4 4 0 0 0 0-8",
			arrow: "M5 12h14m-5-5 5 5-5 5",
			page: "M5 3h10l4 4v14H5Zm9 0v5h5M8 12h8m-8 4h6"
		}[e] })]), M = (e, t, r, i, a) => n("a", {
			href: t,
			"aria-current": r ? "page" : void 0,
			onClick: O(i)
		}, [j(a), n("span", e)]), N = (e, t) => n("span", {
			class: "workspace-status-icon",
			"data-state": t
		}, [n("svg", {
			viewBox: "0 0 24 24",
			fill: "none",
			stroke: "currentColor",
			"stroke-width": 1.7,
			"stroke-linecap": "round",
			"stroke-linejoin": "round",
			"aria-hidden": "true"
		}, t === "unavailable" ? [n("path", { d: "m12 3 10 18H2Z" }), n("path", { d: "M12 9v5m0 3h.01" })] : [n("circle", {
			cx: 12,
			cy: 12,
			r: 9
		}), n("path", { d: t === "loaded" ? "m8 12 3 3 5-6" : "M9 8v8m6-8v8" })]), n("span", {
			class: "workspace-status-tooltip",
			id: "workspace-status-" + encodeURIComponent(e),
			role: "tooltip"
		}, E(t === "loaded" ? "shell.loaded" : t === "disabled" ? "shell.disabled" : "shell.unavailable"))]), P = (e, t, r, i) => n("a", {
			class: "workspace-management-link",
			href: t,
			onClick: O(r)
		}, [
			n("span", { class: "workspace-management-icon" }, [j(i)]),
			n("span", [n("strong", e)]),
			j("arrow")
		]), F = (e) => n("div", { class: "shell-field" }, [n("label", { for: e }, E("shell.module")), n("select", {
			id: e,
			value: S?.module_id || "",
			disabled: !o.length,
			onChange: (e) => {
				let t = e.target.value;
				t && X(() => p?.selectModule(t));
			}
		}, [n("option", { value: "" }, E("shell.chooseModule")), ...o.map((e) => n("option", { value: e.module_id }, m(e.module_id)))])]);
		return n(y, {
			theme: i?.theme || "light",
			locale: i?.locale || "zh-CN",
			styleMountTarget: document.head
		}, { default: () => [n("button", {
			class: "skip-button",
			onClick: () => Je(r.value)
		}, E("shell.skipMain")), n("div", {
			class: "game-shell",
			"data-theme": i?.theme || "light"
		}, [n("aside", {
			class: "shell-sidebar",
			"aria-label": E("shell.moduleNavigation")
		}, [
			n("p", { class: "shell-brand" }, [n("span", {
				class: "shell-brand-mark",
				"aria-hidden": "true"
			}, "☾"), n("span", [n("span", { class: "shell-brand-line" }, E("shell.brandOwner")), n("span", { class: "shell-brand-line" }, E("shell.brandShort"))])]),
			n("nav", { "aria-label": E("shell.mainNavigation") }, [M(E("shell.home"), "#/", x, () => p?.selectHome(), "home"), M(E("shell.moduleManagement"), "#/modules", !!i?.modules, () => p?.selectModules(), "grid")]),
			n("p", { class: "shell-nav-label" }, E("shell.gameModules")),
			n("nav", { "aria-label": E("shell.mountedModules") }, o.map((e) => M(m(e.module_id), "#/module/" + encodeURIComponent(e.module_id), i?.moduleOwner === e.module_id, () => p?.selectModule(e.module_id), "game"))),
			n("div", { class: "shell-settings-slot" }, [n("button", {
				class: "shell-settings",
				type: "button",
				"aria-current": i?.settings && i.settingsOwner === null ? "page" : void 0,
				onClick: () => void X(() => p?.selectSettings())
			}, [j("settings"), n("span", E("shell.global"))]), n("p", { class: "shell-note" }, [
				"GAME LINK",
				n("br"),
				E("shell.tagline")
			])])
		]), n("div", { class: "shell-content" }, [
			n("div", { class: "shell-topbar" }, [
				n("span", E("shell.brandShort")),
				n("span", { "aria-hidden": "true" }, "/"),
				n("span", A)
			]),
			n("div", { class: "shell-mobile" }, [
				n("p", { class: "shell-brand" }, E("shell.brand")),
				n("nav", { "aria-label": E("shell.mobileNavigation") }, [
					k(E("shell.home"), "#/", x, () => p?.selectHome()),
					k(E("shell.moduleManagement"), "#/modules", !!i?.modules, () => p?.selectModules()),
					k(E("shell.global"), "#/settings", !!(i?.settings && i.settingsOwner === null), () => p?.selectSettings())
				]),
				F("module-select-mobile")
			]),
			n("main", {
				ref: r,
				id: "page-root",
				tabindex: -1,
				"aria-labelledby": "page-title"
			}, [
				n(h, {
					class: "shell-heading",
					titleId: "page-title",
					title: A,
					eyebrow: x ? void 0 : S ? "GAME LINK / MODULE" : "GAME LINK / SETTINGS",
					subtitle: x || S ? void 0 : i?.modules ? E("shell.manageModulesIntro") : E("shell.settingsIntro")
				}, { default: () => n(l, {
					onClick: () => {
						p?.state.busy || (p?.refresh(), i?.modules && b?.refresh(!0));
					},
					"aria-disabled": String(_),
					"aria-busy": String(_),
					"aria-label": E("shell.refreshModules")
				}, () => E(_ ? "shell.refreshing" : "shell.refreshModules")) }),
				S ? n("nav", {
					class: "module-tabs",
					"aria-label": E("shell.moduleTabs")
				}, [
					k(E("shell.moduleHome"), "#/module/" + encodeURIComponent(S.module_id), C, () => p?.selectModule(S.module_id)),
					S.pages.some((e) => e.role === "config") ? k(E("shell.businessSettings"), "#/module/" + encodeURIComponent(S.module_id) + "/" + S.pages.find((e) => e.role === "config").route_id, i?.moduleSection === "config", () => p?.selectSettings(S.module_id)) : null,
					S.pages.some((e) => e.role === "aux") ? k(E("shell.auxQueries"), "#/module/" + encodeURIComponent(S.module_id) + "/-/queries", w, () => p?.selectModule(S.module_id, "queries")) : null
				]) : null,
				n(v, {
					class: "shell-status",
					hidden: !_ && !i?.stale && i?.messageKey === "shell.catalogReady",
					tone: i?.stale ? "warning" : "neutral"
				}, { default: () => i?.message || E("shell.preparing") }),
				i?.cleanupPending || R.cleanupPending ? n(l, { onClick: () => {
					R.retryCleanup(), p?.retryCleanup(), G(), e.value++;
				} }, () => E("shell.retryCleanup")) : null,
				D.render(),
				w ? n("nav", {
					class: "query-links",
					"aria-label": E("shell.queryEntries")
				}, S.pages.filter((e) => e.role === "aux").map((e) => k(U(S, e), `#/module/${encodeURIComponent(S.module_id)}/${e.route_id}`, i?.selected?.route === e.route_id, () => p?.select(S.module_id, e.route_id)))) : null,
				C && !a && S.pages.length ? n(g, { title: E("shell.capabilities") }, { default: () => n("div", { class: "module-capabilities" }, S.pages.map((e) => n("span", { key: e.route_id }, U(S, e)))) }) : null,
				w && !a ? n("p", { class: "shell-empty" }, E("shell.chooseQuery")) : null,
				x ? n("section", {
					class: "workspace-index",
					"aria-label": E("shell.brandShort")
				}, [n("div", { class: "workspace-catalog" }, [
					n("div", { class: "workspace-index-heading" }, [n("h2", { class: "shell-eyebrow" }, E("shell.gameCatalog")), n("span", { class: "workspace-count" }, E("shell.moduleCount", { count: o.length }))]),
					...H(o, i?.locale || "zh-CN").map((e) => n("section", {
						class: "workspace-package",
						key: e.key,
						"aria-label": e.title
					}, [n("h3", { class: "workspace-package-title" }, e.title), n("div", { class: "workspace-package-grid" }, e.modules.map((e) => n("article", {
						class: "workspace-module",
						key: e.module_id
					}, [n("div", { class: "workspace-module-heading" }, [n("div", [
						n("div", { class: "workspace-module-title" }, [n("h2", { "aria-level": 4 }, [k(m(e.module_id), "#/module/" + encodeURIComponent(e.module_id), !1, () => p?.selectModule(e.module_id), "workspace-status-" + encodeURIComponent(e.module_id))]), N(e.module_id, e.state)]),
						ne(e),
						e.pages.length ? null : n("p", { class: "workspace-module-description" }, E("shell.noFeatures"))
					]), ie(e)])])))])),
					o.length ? null : n("p", { class: "shell-empty" }, E("shell.emptyCatalog"))
				]), n("aside", {
					class: "workspace-aside",
					"aria-label": E("shell.workspaceManagement")
				}, [
					n("h2", { class: "shell-eyebrow" }, E("shell.workspaceManagement")),
					P(E("shell.global"), "#/settings", () => p?.selectSettings(), "settings"),
					P(E("shell.moduleManagement"), "#/modules", () => p?.selectModules(), "grid")
				])]) : null,
				n("div", {
					ref: t,
					id: "module-container",
					hidden: !a
				}),
				n("div", {
					class: "settings-container",
					hidden: !i?.settings || !(!i.settingsOwner || S)
				}, [n("div", {
					ref: s,
					id: "settings-container"
				})]),
				n("div", {
					class: "module-dashboard",
					hidden: !i?.modules
				}, [n("div", {
					ref: c,
					id: "module-management-container",
					hidden: d.value
				}), i?.modules ? n(l, {
					size: "large",
					onClick: d.value ? J : Y
				}, () => d.value ? E("shell.closeMaintenance") : E("shell.maintenance")) : null]),
				n("div", {
					ref: u,
					id: "maintenance-container",
					hidden: !d.value
				}),
				!x && !i?.modules && !i?.settings && !C && !w && !i?.mounted || i?.settingsOwner && !S ? n("p", { class: "shell-empty" }, i?.cleanupPending ? E("shell.cleanupReopen") : E(a ? "shell.modulePreparing" : "shell.routeMissing")) : null
			]),
			n("footer", { class: "shell-footer" }, [n("a", {
				class: "shell-project-link",
				href: "https://github.com/yomihime/astrbot_plugin_yomihime_game_link",
				target: "_blank",
				rel: "noopener noreferrer"
			}, [n("span", E("shell.brand")), n("span", { class: "shell-project-english" }, [T() === "en-US" ? " " : " / Yomihime Game Link ", n("span", {
				class: "shell-project-spark",
				"aria-hidden": "true"
			}, "✧")])])])
		])])] });
	};
} }), Gt = e(Wt);
Gt.mount("#app"), window.addEventListener("pagehide", () => Gt.unmount(), { once: !0 });
//#endregion
