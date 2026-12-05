import { Navigate } from "react-router-dom";
import { PortalHomeLink } from "../components/PortalHomeLink";
import { NotificationsPanel, TicketsPanel } from "../components/SupportCenter";
import { useAuth } from "../features/auth";

const administrator = (role?: string) => role === "owner" || role === "admin";

export function NotificationsPage() {
  const { user } = useAuth();
  return <main className="ops-page masters-page"><header className="masters-heading"><PortalHomeLink /><h1>Notifications</h1></header>
    <section className="ops-grid ops-grid-single"><NotificationsPanel scope="tenant" canPost={administrator(user?.role)} /></section></main>;
}

export function SupportTicketsPage() {
  const { user } = useAuth();
  if (user && !administrator(user.role)) return <Navigate to="/portal/notifications" replace />;
  return <main className="ops-page masters-page"><header className="masters-heading"><PortalHomeLink /><h1>Support &amp; Tickets</h1></header>
    <p className="social-caption">Ask the Tenali team a question, follow tickets the Tenali team raised for your workspace and reply to announcements. Only your workspace's owners and admins can see these threads.</p>
    <section className="ops-grid ops-grid-single"><TicketsPanel scope="tenant" /></section></main>;
}
