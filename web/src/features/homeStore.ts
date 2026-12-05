/** The working store remembered in this browser, and the signed-in member's home store. */
export const STORE_KEY = "tenali.selectedStore";
const STORE_OWNER_KEY = "tenali.selectedStore.user";

type StoreUser = { user_id: string; default_store_id?: string | null; store_ids?: string[] | null };

/**
 * After sign-in, start each member in their home store. A different person signing in on the same browser does not
 * inherit the previous person's store, and a remembered store the member may no longer use is replaced.
 */
export function applyHomeStore(user: StoreUser | null | undefined) {
  if (!user) return;
  try {
    const current = localStorage.getItem(STORE_KEY);
    const newPerson = localStorage.getItem(STORE_OWNER_KEY) !== user.user_id;
    const notAllowed = Boolean(user.store_ids && current && !user.store_ids.includes(current));
    if (newPerson || notAllowed || !current) {
      const home = user.default_store_id || user.store_ids?.[0] || "";
      if (home) localStorage.setItem(STORE_KEY, home);
      else localStorage.removeItem(STORE_KEY);
    }
    localStorage.setItem(STORE_OWNER_KEY, user.user_id);
  } catch {
    // Storage can be unavailable in private browsing; the store picker then falls back to the default store.
  }
}
