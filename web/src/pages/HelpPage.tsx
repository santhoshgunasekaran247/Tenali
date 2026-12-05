import { useRef, useState } from "react";
import { Link } from "react-router-dom";
import { Download, PlayCircle, Search } from "lucide-react";
import { PortalHomeLink } from "../components/PortalHomeLink";
import overview from "../content/tutorials/overview.json";
import detailed from "../content/tutorials/detailed.json";

type TutorialStep = {
  id: string; title: string; screen: string | null; menu?: string; points?: string[];
  narration: string; explain: string[]; how?: string[]; start: number; end: number;
};
type TutorialChapter = { title: string; summary: string; start: number; steps: TutorialStep[] };
export type Tutorial = {
  id: string; title: string; summary: string; video: string; poster: string; captions: string;
  chaptersTrack: string; pdf: string | null; duration: number; chapters: TutorialChapter[];
};

export const tutorials = [overview, detailed] as Tutorial[];

export function clock(seconds: number) {
  const whole = Math.max(0, Math.round(seconds));
  return `${Math.floor(whole / 60)}:${String(whole % 60).padStart(2, "0")}`;
}

export function matchesSearch(step: TutorialStep, search: string) {
  const words = search.trim().toLowerCase().split(/\s+/).filter(Boolean);
  if (!words.length) return true;
  const text = [step.title, step.menu, ...step.explain, ...(step.how || []), ...(step.points || [])].join(" ").toLowerCase();
  return words.every(word => text.includes(word));
}

export function HelpPage() {
  const [guideId, setGuideId] = useState(detailed.id);
  const [search, setSearch] = useState("");
  const [now, setNow] = useState(0);
  const videoRef = useRef<HTMLVideoElement>(null);
  const guide = tutorials.find(item => item.id === guideId) || tutorials[0];
  const built = guide.duration > 0;

  const play = (seconds: number) => {
    const video = videoRef.current;
    if (!video) return;
    video.currentTime = seconds;
    video.scrollIntoView({ behavior: "smooth", block: "center" });
    void video.play().catch(() => undefined);
  };

  return <main className="ops-page masters-page help-page">
    <header className="masters-heading"><PortalHomeLink /><h1>Help & Guides</h1>
      <p className="masters-intro">Watch a short tour, or follow the step-by-step guide at your own pace. Press any step to play that part
        of the video, or open the screen it talks about. The guide is also available as a PDF to print or read offline.</p></header>

    <div className="help-tabs" role="tablist" aria-label="Choose a guide">
      {tutorials.map(item => <button key={item.id} type="button" role="tab" aria-selected={item.id === guide.id}
        className={item.id === guide.id ? "active" : undefined} onClick={() => { setGuideId(item.id); setNow(0); }}>
        <strong>{item.title}</strong><span>{item.duration ? clock(item.duration) : "Coming soon"} · {item.chapters.length} parts</span>
      </button>)}
    </div>

    <section className="help-player">
      <div className="help-video">
        {built ? <video key={guide.id} ref={videoRef} controls preload="metadata" playsInline poster={guide.poster}
          aria-label={`${guide.title} video`} onTimeUpdate={event => setNow(event.currentTarget.currentTime)}>
          <source src={guide.video} type="video/mp4" />
          <track kind="captions" src={guide.captions} srcLang="en" label="English" />
          <track kind="chapters" src={guide.chaptersTrack} srcLang="en" label="Chapters" />
          Your browser cannot play this video. Read the steps below.
        </video> : <p className="help-video-missing">This video is being prepared. The written steps below already work.</p>}
        <div className="help-video-meta">
          <p>{guide.summary}</p>
          {guide.pdf ? <a className="btn light" href={guide.pdf} download><Download size={16} /> Download the PDF guide</a> : null}
        </div>
      </div>
      <nav className="help-chapters" aria-label="Chapters">
        <h2>Chapters</h2>
        <ol>{guide.chapters.map(chapter => {
          const current = built && now >= chapter.start && (chapter.steps[chapter.steps.length - 1]?.end ?? 0) > now;
          return <li key={chapter.title}><button type="button" disabled={!built} aria-current={current ? "true" : undefined}
            onClick={() => play(chapter.start)}>
            <span className="help-time">{built ? clock(chapter.start) : "—"}</span>
            <span><strong>{chapter.title}</strong><small>{chapter.summary}</small></span>
          </button></li>;
        })}</ol>
      </nav>
    </section>

    <section className="help-steps" aria-label="Steps">
      <div className="help-steps-head">
        <h2>Every step, in writing</h2>
        <label className="help-search"><Search size={16} aria-hidden="true" />
          <input type="search" value={search} placeholder="Search the guide, e.g. GST, stock, close the day"
            aria-label="Search the guide" onChange={event => setSearch(event.target.value)} /></label>
      </div>
      {guide.chapters.map(chapter => {
        const steps = chapter.steps.filter(step => matchesSearch(step, search));
        if (!steps.length) return null;
        return <section key={chapter.title} className="help-chapter">
          <h3>{chapter.title}</h3>
          <ol>{steps.map(step => <li key={step.id} className={built && now >= step.start && now < step.end ? "playing" : undefined}>
            <div className="help-step-head">
              <strong>{step.title}</strong>
              {step.menu ? <span className="help-menu">{step.menu}</span> : null}
            </div>
            {step.explain.map(text => <p key={text}>{text}</p>)}
            {step.points?.length ? <ul>{step.points.map(point => <li key={point}>{point}</li>)}</ul> : null}
            {step.how?.length ? <ol className="help-how">{step.how.map(text => <li key={text}>{text}</li>)}</ol> : null}
            <div className="help-step-actions">
              {built ? <button type="button" className="btn light" onClick={() => play(step.start)}>
                <PlayCircle size={16} /> Play from {clock(step.start)}</button> : null}
              {step.screen && step.screen !== "/portal/help" ? <Link className="btn light" to={step.screen}>Open this screen</Link> : null}
            </div>
          </li>)}</ol>
        </section>;
      })}
      {guide.chapters.every(chapter => !chapter.steps.some(step => matchesSearch(step, search)))
        ? <p className="ops-note">No step matches “{search}”. Try a simpler word, or raise a query from Queries.</p> : null}
    </section>
  </main>;
}
