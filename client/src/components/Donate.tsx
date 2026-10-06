import { useState } from "react";
import { Copy } from "lucide-react";
import bitcoinIcon from "../assets/networks/bitcoin.png";
import bnbIcon from "../assets/networks/bnb.png";
import tronIcon from "../assets/networks/tron.png";

const wallets = [
  {
    id: "tron",
    network: "Tron",
    address: "TEe5NkQM6UpYYgF8BDqjZP5yDUKWXkpRgb",
    icon: tronIcon,
  },
  {
    id: "bsc",
    network: "BNB Smart Chain",
    address: "0x0044a72bf85c088B3aeEe9A6579f9cA7FCC9bA29",
    icon: bnbIcon,
  },
  {
    id: "btc",
    network: "Bitcoin",
    address: "bc1qxzexdw0n5t9v6zfgl7sax9kdz6rasmvqft4yzh",
    icon: bitcoinIcon,
  },
] as const;

export function Donate() {
  const [copiedId, setCopiedId] = useState<string | null>(null);

  const copyAddress = async (id: string, address: string) => {
    await navigator.clipboard.writeText(address);
    setCopiedId(id);
    window.setTimeout(() => setCopiedId(null), 1500);
  };

  return (
    <ul className="space-y-3">
      {wallets.map((wallet) => (
        <li
          key={wallet.id}
          className="rounded-2xl border border-white/10 bg-panel/70 px-4 py-3"
        >
          <div className="flex items-center gap-3">
            <img
              src={wallet.icon}
              alt=""
              width={36}
              height={36}
              className="size-9 shrink-0 rounded-full"
            />
            <p className="min-w-0 flex-1 font-bold">{wallet.network}</p>
            <button
              type="button"
              onClick={() => void copyAddress(wallet.id, wallet.address)}
              className="inline-flex min-h-11 shrink-0 items-center justify-center gap-2 rounded-2xl bg-studio px-4 py-2 text-sm font-bold"
            >
              <Copy size={16} aria-hidden />
              {copiedId === wallet.id ? "Copied" : "Copy"}
            </button>
          </div>
          <p className="mt-2 break-all font-mono text-sm text-muted">{wallet.address}</p>
        </li>
      ))}
    </ul>
  );
}
