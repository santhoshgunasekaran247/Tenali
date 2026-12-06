import { useEffect, useState } from "react";
import { accountRequest } from "../features/shop";
import { featureExplanation } from "../features/featureControls";
import type { CompanyFeatures } from "../types";
import { FloatingAlert } from "./Notifications";

type Key = "ai" | "storefront" | "books";
const LABEL: Record<Key, string> = { ai: "Tenali AI", storefront: "Online store", books: "Books (accounting)" };
const OFF_EFFECT: Record<Key, string> = {
  ai: "The AI assistant, bill reading and voice entry stop for this workspace. Saved history and drafts stay.",
  storefront: "The online store goes offline. Existing orders, tracking and reconciliation continue.",
  books: "The workspace cannot open the books. Sales, purchases and payments keep working.",
};
const ON_EFFECT: Record<Key, string> = {
  ai: "The owner or admin can then switch AI on in Company setup. Their saved choice is restored; this does not force it on.",
  storefront: "The tenant's saved online store choice is restored; this does not force it on.",
  books: "The owner or admin can then open the books in Company setup → First-day setup.",
};

/** Platform switches that decide which features a workspace may use. Open request tickets are resolved automatically. */
export function PlatformWorkspaceFeatures({ companyId }: { companyId: string }) {
  const [features, setFeatures] = useState<CompanyFeatures | null>(null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  useEffect(() => {
    let active = true;
    void accountRequest<CompanyFeatures>(`/workspaces/${companyId}/features`, undefined, "platform")
      .then(result => { if (active) setFeatures(result); })
      .catch(failure => { if (active) setError(String(failure)); });
    return () => { active = false; };
  }, [companyId]);
  const change = async (key: Key) => {
    const status = features?.[key];
    if (!status) return;
    const allow = !status.platform_allowed;
    if (!window.confirm(`${allow ? "Allow" : "Block"} ${LABEL[key]} for this workspace?\n\n${allow ? ON_EFFECT[key] : OFF_EFFECT[key]}\n\nThe workspace owners and admins get a notification.`)) return;
    setBusy(true); setError("");
    try {
      setFeatures(await accountRequest<CompanyFeatures>(`/workspaces/${companyId}/features`, {
        method: "PATCH", body: JSON.stringify({ feature_key: key, platform_allowed: allow, expected_version: status.version }),
      }, "platform"));
    } catch (failure) { setError(failure instanceof Error ? failure.message : String(failure)); }
    finally { setBusy(false); }
  };
  const keys = (["ai", "storefront", "books"] as const).filter(key => features?.[key]);
  return <section className="workspace-feature-controls" aria-label="Workspace feature availability">
    {error ? <FloatingAlert>{error}</FloatingAlert> : null}
    {!features ? <p>{error ? "Unable to load features. Close and reopen to retry." : "Loading features..."}</p> : <>
      {keys.map(key => {
        const status = features[key]!;
        const locked = key === "books" && status.platform_allowed && Boolean(status.in_use);
        return <div className="workspace-feature-row" key={key}>
          <div><strong>{LABEL[key]}</strong>
            <p className="social-caption">Platform: {status.platform_allowed ? "allowed" : "blocked"} · Workspace: {status.tenant_enabled ? "on" : "off"} · In effect: {status.effective_enabled ? "on" : "off"}</p>
            <p className="social-caption">{locked
              ? "The books are in use, so they cannot be blocked here. Use Remove books only (needs two approvers); the workspace can open them again later."
              : featureExplanation(status)}</p>
          </div>
          <button type="button" className="btn light" disabled={busy || locked} title={locked ? "Books in use: use Remove books only" : undefined} onClick={() => void change(key)}>
            {status.platform_allowed ? "Block" : "Allow"} {LABEL[key]}
          </button>
        </div>;
      })}
      <p className="social-caption">Blocking keeps the workspace's own choice, so allowing again restores it. Allowing a feature closes the workspace's open request for it.</p>
    </>}
  </section>;
}
