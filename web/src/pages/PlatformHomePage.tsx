import { useEffect, useRef, useState } from "react";
import { Link } from "react-router-dom";
import { ArrowDownRight, ArrowRight, BarChart3, Boxes, CircleDollarSign, ClipboardList, Globe2, Landmark, LifeBuoy, Menu, PackageCheck, Sparkles, Store, UsersRound, X } from "lucide-react";
import { policyPath, policyRequest, type PublicPolicy } from "../features/policies";
import overview from "../content/tutorials/overview.json";
import { useDismissOutside } from "../features/useDismissOutside";
import "./platform-home.css";

const capabilities = [
  { icon: Boxes, number: "01", title: "Add the things you sell", text: "Keep product names, prices, GST codes and stock in one list. Already have an Excel sheet? Download the ready-made template and bulk upload products, stock, customers or suppliers in one go." },
  { icon: ClipboardList, number: "02", title: "Make a bill in seconds", text: "Choose the customer and products and save. GST, the payment and the stock that left the shop are all recorded together. Make quotations, take sales returns and give refunds too." },
  { icon: PackageCheck, number: "03", title: "Buy stock and return it", text: "Save supplier bills, let your stores ask for stock, return goods to a supplier and write off damaged items. Stock and the amount you owe stay correct." },
  { icon: BarChart3, number: "04", title: "See what is left in stock", text: "Check how much stock you have, what is running low and which store has it. Dashboards show what needs your attention first." },
  { icon: CircleDollarSign, number: "05", title: "Know who has paid", text: "Record cash, UPI, card and bank payments. See which customers still owe you, which suppliers you need to pay, and match card machine payouts with your bank." },
  { icon: Landmark, number: "06", title: "Books without the jargon", text: "Open your books once and every bill and payment goes into them automatically. Close each shop's day in one step, then see your profit, balance sheet and GST reports in plain English." },
  { icon: Store, number: "07", title: "Sell on your own website", text: "Your products become your online shop. Customers can send a WhatsApp enquiry or pay online with Razorpay. Add your own domain when you are ready." },
  { icon: Sparkles, number: "08", title: "Ask Tenali AI for help", text: "Turn a supplier bill photo into a draft purchase, or a catalogue into a bulk upload file. You check everything before it is saved. AI needs to be enabled." },
  { icon: LifeBuoy, number: "09", title: "Help is built in", text: "Short videos and a printable guide sit inside the app. Ask the Tenali team a question from Queries and follow any ticket raised for your business." },
];

function tourTime(seconds: number) {
  const whole = Math.round(seconds);
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

export function PlatformHomePage() {
  const [menuOpen, setMenuOpen] = useState(false);
  const [contactEmail, setContactEmail] = useState("");
  const [contactUnavailable, setContactUnavailable] = useState(false);
  const videoRef = useRef<HTMLVideoElement>(null);
  const menuRef = useRef<HTMLElement>(null);
  const menuToggleRef = useRef<HTMLButtonElement>(null);
  useDismissOutside(menuRef, () => setMenuOpen(false), menuOpen, menuToggleRef);
  const [videoNotice, setVideoNotice] = useState("");
  useEffect(() => {
    let active = true;
    void policyRequest<PublicPolicy>("/legal/platform/contact").then(policy => {
      if (active) {
        setContactEmail(policy.content.contact_email);
        setContactUnavailable(!policy.content.contact_email);
      }
    }).catch(() => {
      if (active) setContactUnavailable(true);
    });
    return () => { active = false; };
  }, []);

  return <div className="marketing">
    <a className="marketing-skip" href="#main-content">Skip to content</a>
    <header className="marketing-header">
      <a className="marketing-brand" href="#top" aria-label="Tenali home"><img src="/tenali-logo.png" alt="Tenali" /></a>
      <button ref={menuToggleRef} className="marketing-menu" type="button" aria-expanded={menuOpen} aria-controls="marketing-nav" aria-label={menuOpen ? "Close menu" : "Open menu"} onClick={() => setMenuOpen(!menuOpen)}>{menuOpen ? <X size={21} /> : <Menu size={21} />}</button>
      <nav ref={menuRef} id="marketing-nav" className={menuOpen ? "marketing-nav is-open" : "marketing-nav"} aria-label="Main navigation" onClick={() => setMenuOpen(false)}>
        <a href="#what-we-do">What you can do</a><a href="#how-it-works">Getting started</a><a href="#demo">Watch the video</a><a href="#about">Who it is for</a><a href="#contact">Contact</a>
        <Link className="marketing-nav-login" to="/login">Sign in</Link><Link className="marketing-button small" to="/register">Set up my business <ArrowRight size={16} /></Link>
      </nav>
    </header>

    <main id="main-content">
      <section className="marketing-hero" id="top">
        <div className="marketing-container hero-grid">
          <div className="hero-copy">
            <p className="marketing-kicker"><span /> FOR SHOPS, TRADERS AND SELLERS</p>
            <h1>Your stock, bills and accounts.<br/><em>Your shop. All connected.</em></h1>
            <p className="hero-description">Run your day-to-day operations, manage inventory, record purchases and sales, and keep your accounting and payments together, in plain English. Your own ecommerce website connects to the same products, orders and stock, with AI help beside your work, from buying goods to delivering orders.</p>
            <div className="marketing-actions"><Link className="marketing-button" to="/register">Set up my business <ArrowRight size={18} /></Link><a className="marketing-button secondary" href="#demo">Watch Tenali in {Math.max(1, Math.round(overview.duration / 60))} minutes <ArrowDownRight size={18} /></a></div>
            <p className="hero-note">Works in your web browser on a laptop, tablet or phone · Nothing to install · Start small and switch on more when you need it.</p>
          </div>
          <div className="hero-visual">
            <div className="hero-visual-label"><span /> A QUICK CHECK OF YOUR BUSINESS</div>
            <img className="workspace-screenshot" src="/tenali-workspace-preview.jpg" alt="Tenali operations dashboard showing sample business data" />
            <p className="preview-caption">A real Tenali screen, with sample numbers.</p>
          </div>
        </div>
      </section>

      <section className="marketing-strip" aria-label="Everyday tasks"><div className="marketing-container"><span>WHAT DID I SELL?</span><span>WHAT IS LEFT?</span><span>WHO STILL NEEDS TO PAY?</span><ArrowRight size={19}/></div></section>

      <section className="marketing-section" id="what-we-do"><div className="marketing-container">
        <div className="section-intro"><div><p className="marketing-kicker">WHAT YOU CAN DO</p><h2>The work you do every day.<br/><em>Without jumping between lists.</em></h2></div><p>A sale, a purchase, a payment or a stock check. Keep these records in the same app, so you know where to look when you need an answer.</p></div>
        <div className="capability-grid">{capabilities.map(({icon: Icon, number, title, text}) => <article className="capability" key={number}><div className="capability-top"><Icon size={23} strokeWidth={1.6}/><span>{number}</span></div><h3>{title}</h3><p>{text}</p></article>)}</div>
        <div className="marketing-online-guide"><h3>Your website, connected to your daily work</h3><p>Customers can collect several products into a WhatsApp enquiry list, then talk to you about quantities and prices. That conversation is not a paid order. To accept online purchases, connect Razorpay for payments and choose Shiprocket, your own courier or store pickup. You can also connect a domain you own.</p><p>These are choices, not compulsory extras. AI, online checkout and provider accounts need the relevant setup and access; they are not switched on just by signing up.</p></div>
      </div></section>

      <section className="marketing-how" id="how-it-works"><div className="marketing-container how-grid"><div><p className="marketing-kicker light">GETTING STARTED</p><h2>Start with your shop.<br/>Then your first product.</h2><p>You do not have to set up everything at once. Begin with the basics and use the other tools when you need them.</p><Link className="marketing-text-link light-link" to="/register">Set up my business <ArrowRight size={17}/></Link></div>
        <div className="steps"><div><span>01</span><div><h3>Create your business account</h3><p>Sign up, then add your business details and stores.</p></div></div><div><span>02</span><div><h3>Add products and people</h3><p>Add what you sell, your customers and your suppliers. Use the bulk upload template for a longer list.</p></div></div><div><span>03</span><div><h3>Record your first sale</h3><p>Make a bill, record the payment and check your stock. Open your books when you want profit and GST reports, and share your online shop when it is ready.</p></div></div></div>
      </div></section>

      <section className="marketing-section demo-section" id="demo"><div className="marketing-container demo-grid"><div className="demo-intro"><p className="marketing-kicker">WATCH THE VIDEO</p><h2>Tenali in {Math.max(1, Math.round(overview.duration / 60))} minutes.<br/><em>Simple, affordable, for everyone.</em></h2><p>See what Tenali does, from your first product to your daily accounts, your online shop and getting help. Everything is in plain English, so you never need to be an accountant.</p><p className="demo-disclaimer">Narrated with captions and quiet background music. The app screens use a sample shop with made-up data. The full step-by-step video, with timings for every topic and a printable PDF guide, is inside your workspace under Help &amp; Guides.</p></div>
        <div className="demo-player"><video controls preload="metadata" playsInline ref={videoRef} aria-label={overview.title} poster={overview.poster}
          onError={() => setVideoNotice("The video could not be loaded. Please try again later, or sign in and open Help & Guides.")}>
          <source src={overview.video} type="video/mp4"/><track kind="captions" src={overview.captions} srcLang="en" label="English"/><track kind="chapters" src={overview.chaptersTrack} srcLang="en" label="Chapters"/>Your browser cannot play this video.</video><div className="demo-player-caption"><span><span className="demo-dot"/> SAMPLE DATA · PAUSE ANY TIME</span><span>{tourTime(overview.duration)} · CAPTIONS AVAILABLE</span></div></div>
        {videoNotice ? <p className="demo-notice" role="status">{videoNotice}</p> : null}
      </div></section>

      <section className="marketing-about" id="about"><div className="marketing-container about-grid"><div><p className="marketing-kicker">WHO IS IT FOR?</p><h2>For people who buy<br/><em>and sell products.</em></h2></div><div><p className="about-lead">A shop, a trading business or a seller with stock to manage. Tenali helps you keep the everyday records together, with your own online shop and AI help when you need it.</p><p>Use it yourself or give your team their own access. You can keep selling at your counter without opening an online shop. Tenali is made by Sru Global.</p><div className="about-values"><span><UsersRound size={19}/> Work on your own or with a team</span><span><Globe2 size={19}/> Your own online shop</span></div></div></div></section>

      <section className="marketing-contact" id="contact"><div className="marketing-container contact-grid"><div><p className="marketing-kicker light">LET’S GET STARTED</p><h2>Your next bill.<br/>Your next stock check.</h2><p>Keep them in one place. Set up your business or contact us if you need help deciding.</p></div><div className="contact-actions"><Link className="marketing-button contact-button" to="/register">Set up my business <ArrowRight size={18}/></Link>{contactEmail ? <a className="contact-link" href={`mailto:${contactEmail}`}>{contactEmail} <ArrowRight size={17}/></a> : contactUnavailable ? <p>Contact details could not be loaded. Please try the business information page.</p> : <p>Loading contact details…</p>}<Link className="contact-link" to={policyPath("platform", "contact")}>Contact & business information <ArrowRight size={17}/></Link><p>Questions about an order? Please contact the seller directly through their storefront.</p></div></div></section>
    </main>
    <footer className="marketing-footer"><div className="marketing-container footer-grid"><div><img src="/tenali-logo.png" alt="Tenali" /><p>Products, bills, stock and your online shop.<br/>Made by Sru Global.</p></div><div><strong>EXPLORE</strong><a href="#what-we-do">What you can do</a><a href="#demo">Watch the video</a><Link to="/login">Sign in</Link></div><div><strong>INFORMATION</strong><Link to={policyPath("platform", "contact")}>Contact</Link><Link to={policyPath("platform", "privacy")}>Privacy</Link><Link to={policyPath("platform", "terms")}>Terms</Link><Link to={policyPath("platform", "data-deletion")}>Data deletion</Link></div></div><div className="marketing-container footer-bottom"><span>© {new Date().getFullYear()} Sru Global. Tenali.</span><a href="#top">BACK TO TOP ↑</a></div></footer>
  </div>;
}
