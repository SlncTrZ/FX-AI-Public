export type ControlScope = "CHECKING" | "VIEWER" | "OWNER" | "UNVERIFIED";

/** Presentation capability only. The authenticated gateway/backend enforce authority. */
export function capabilityScope(value: unknown, browserOrigin: string): ControlScope {
 if(!value || typeof value!=="object" || Array.isArray(value))return "UNVERIFIED";
 const v=value as Record<string,unknown>;
 if(v.scope==="viewer" && v.control_actions===false)return "VIEWER";
 if(v.scope==="owner" && v.control_actions===true && v.authenticated===true &&
    v.transport==="HTTPS_OWNER_TUNNEL" && v.origin===browserOrigin){
  try{if(new URL(browserOrigin).protocol==="https:")return "OWNER"}catch{/* invalid origin */}
 }
 return "UNVERIFIED";
}

/** Version labels never confer control authority. */
export function capabilityVersion(value: unknown): string | null {
 if(!value || typeof value!=="object")return null;
 const tag=(value as Record<string,unknown>).release_tag;
 return typeof tag==="string" && /^v0\.(?:0\.[1-9][0-9]*|[1-9][0-9]*\.[0-9]+)$/.test(tag)?tag:null;
}
