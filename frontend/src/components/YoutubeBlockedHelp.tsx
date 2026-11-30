import { Link } from "react-router-dom";

import { useT } from "../i18n";

/** True for the import error the backend gives when YouTube refuses our server (importing/youtube.py). */
export const isYoutubeBlocked = (error: string | null | undefined) =>
  !!error && /YouTube blocked the download/i.test(error);

/** Shown instead of the raw error when YouTube blocked an import: how to get the file and upload it. */
export function YoutubeBlockedHelp() {
  const t = useT();
  return (
    <div className="space-y-4 rounded-2xl border border-line bg-surface p-6" data-testid="youtube-blocked">
      <div className="space-y-1">
        <p className="font-medium text-ink">{t("YouTube didn't let us download this video")}</p>
        <p className="text-sm text-muted">
          {t("YouTube often blocks downloads from servers. Uploading the file always works, and gives the best quality.")}
        </p>
      </div>
      <ol className="list-decimal space-y-1.5 ps-5 text-sm text-ink-soft">
        <li>{t("Open YouTube Studio and go to Content.")}</li>
        <li>{t("Point at the video, click ⋮ (Options) and choose Download.")}</li>
        <li>{t("Upload the downloaded file to Twapza.")}</li>
      </ol>
      <div className="flex flex-wrap items-center gap-4">
        <Link
          to="/app"
          className="rounded-lg bg-brand-500 px-4 py-2 text-sm font-semibold text-black transition hover:bg-brand-400"
        >
          {t("Upload the file")}
        </Link>
        <a
          href="https://studio.youtube.com/"
          target="_blank"
          rel="noreferrer"
          className="text-sm text-brand-400 hover:underline"
        >
          {t("Open YouTube Studio")}
        </a>
      </div>
    </div>
  );
}
