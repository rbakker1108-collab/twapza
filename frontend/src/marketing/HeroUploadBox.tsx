import { useAuth } from "../auth/AuthProvider";
import { useT } from "../i18n";
import { Link } from "./links";

/** The website's main call to action: upload a video (sign-up first when not logged in). */
export function HeroUploadBox() {
  const t = useT();
  const { account } = useAuth();
  const to = account ? "/app" : "/signup";
  return (
    <div className="mx-auto max-w-xl lg:mx-0">
      <Link
        to={to}
        className="group flex flex-col items-center gap-3 rounded-2xl border-2 border-dashed border-line-strong bg-surface/70 px-6 py-7 text-center shadow-2xl shadow-black/40 transition hover:border-brand-500/70"
      >
        <span className="flex h-11 w-11 items-center justify-center rounded-full bg-brand-500/15 text-brand-400">
          <svg viewBox="0 0 24 24" className="h-6 w-6" aria-hidden>
            <path fill="none" stroke="currentColor" strokeWidth="2" strokeLinecap="round" strokeLinejoin="round"
                  d="M12 16V4m0 0-4 4m4-4 4 4M4 16v3a1 1 0 0 0 1 1h14a1 1 0 0 0 1-1v-3" />
          </svg>
        </span>
        <span className="rounded-xl bg-brand-500 px-5 py-3 font-semibold text-black transition group-hover:bg-brand-400">
          {t("Upload a video for free")}
        </span>
        <span className="text-sm text-muted">{t("mp4, mov or mkv · up to 3 hours")}</span>
      </Link>
      <p className="mt-3 text-sm text-muted">
        {t("Posted it on YouTube? Download it in YouTube Studio (⋮ → Download) for the best quality.")}{" "}
        <Link to="/how-it-works" className="text-brand-400 hover:underline">
          {t("See how it works")}
        </Link>
      </p>
    </div>
  );
}
