import { Donate } from "../components/Donate";

export function SupportView() {
  return (
    <div className="mx-auto flex min-h-screen max-w-xl flex-col justify-center px-4 py-12 sm:px-6">
      <a href="#/" className="text-sm font-bold text-muted">
        Back
      </a>
      <h1 className="mt-6 font-display text-4xl font-extrabold">Support</h1>
      <p className="mt-3 text-lg leading-relaxed text-ink">
        If you liked the game, you can send a little support. Only if you want to. Thank you!
      </p>
      <p className="mt-2 text-muted">Use the network that matches the address.</p>
      <div className="mt-8">
        <Donate />
      </div>
      <h2 className="mt-10 font-display text-2xl font-extrabold">Suggestions</h2>
      <p className="mt-2 text-muted">
        Got an idea for the game? Email{" "}
        <a
          href="mailto:yasinj472@gmail.com"
          className="font-extrabold text-wave underline decoration-wave/50 underline-offset-4"
        >
          yasinj472@gmail.com
        </a>
      </p>
    </div>
  );
}
