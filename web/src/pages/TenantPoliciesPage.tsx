import { Link } from "react-router-dom";
import { FloatingAlert } from "../components/Notifications";
import { PolicyEditor } from "../components/PolicyEditor";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { useAuth } from "../features/auth";

export function TenantPoliciesPage() {
  const { user } = useAuth();
  return <main className="ops-page masters-page"><header className="masters-heading"><PortalHomeLink /><Link className="ops-inline-link" to="/portal/company?tab=details">← Back to Company Setup</Link><h1>Store Policies</h1></header>
    {user && ["owner", "admin"].includes(user.role) ? <PolicyEditor key={user.company_id} scope="tenant" /> : <FloatingAlert>Only owners and administrators can manage store policies.</FloatingAlert>}
  </main>;
}
