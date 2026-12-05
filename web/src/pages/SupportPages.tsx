import { Navigate } from "react-router-dom";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { NotificationsPanel, QueriesPanel, TicketsPanel } from "../components/SupportCenter";
import { useAuth } from "../features/auth";

const administrator = (role?: string) => role === "owner" || role === "admin";

export function NotificationsPage() {
  const { user } = useAuth();
  return <main className="ops-page masters-page"><header className="masters-heading"><PortalHomeLink /><h1>Notifications</h1></header>
    <section className="ops-grid ops-grid-single"><NotificationsPanel scope="tenant" canPost={administrator(user?.role)} /></section></main>;
}

export function SupportQueriesPage() {
  const { user } = useAuth();
  if (user && !administrator(user.role)) return <Navigate to="/portal/notifications" replace />;
  return <main className="ops-page masters-page"><header className="masters-heading"><PortalHomeLink /><h1>Queries</h1>
      <p className="masters-intro">Chat with the Tenali team. Announcements from the team also appear here so you can reply. Once a query is closed nobody can add to it; raise a new query instead. If the Tenali team replies and nobody from your workspace answers within 2 days, the query closes automatically. Only your workspace's owners and admins can see these conversations.</p></header>
    <section className="ops-grid ops-grid-single"><QueriesPanel scope="tenant" /></section></main>;
}

export function SupportTicketsPage() {
  const { user } = useAuth();
  if (user && !administrator(user.role)) return <Navigate to="/portal/notifications" replace />;
  return <main className="ops-page masters-page"><header className="masters-heading"><PortalHomeLink /><h1>Tickets</h1>
      <p className="masters-intro">Tickets the Tenali team has raised for your workspace. Add comments to help resolve them; the team updates the status. To ask the team something, use Queries.</p></header>
    <section className="ops-grid ops-grid-single"><TicketsPanel scope="tenant" /></section></main>;
}
