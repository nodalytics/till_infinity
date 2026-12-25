import { Empty } from "@/components/bits";
import { ago, money, stamp } from "@/lib/format";
import type { Book, Held, Venues } from "@/lib/types";

/**
 * Every venue's open positions from the record, then the MT5 terminal's own
 * snapshot where one is written. The two are different sources and say so:
 * the record is the engine's view, the snapshot is the broker's.
 */
export default function Positions({
  book,
  venues,
  needle,
}: {
  book: Book | null;
  venues: Venues | null;
  needle: string;
}) {
  const rows = venues?.venues.flatMap((venue) => venue.positions) ?? [];
  const mt5 = venues?.venues.some((venue) => venue.name === "MT5") ?? false;
  return (
    <>
      <Open rows={rows} venues={venues} needle={needle} />
      {venues && <Stale venues={venues} />}
      {book && (book.present || mt5) && (
        <div className="section">
          <h3 className="heading">
            MT5 terminal
            <span>the broker&apos;s own snapshot, written beside the desk</span>
          </h3>
          <Snapshot book={book} needle={needle} />
        </div>
      )}
    </>
  );
}

function Open({ rows, venues, needle }: { rows: Held[]; venues: Venues | null; needle: string }) {
  const text = needle.trim().toLowerCase();
  const shown = text
    ? rows.filter((row) =>
        `${row.venue} ${row.instrument} ${row.strategy} ${row.rule} ${row.side}`
          .toLowerCase()
          .includes(text),
      )
    : rows;
  const naked = rows.filter((row) => !row.stop_held).length;
  const external = rows.filter((row) => row.external).length;
  const emulated = rows.filter((row) => row.stop_held === "emulated").length;

  if (venues == null) return <Empty>Reading the record.</Empty>;

  return (
    <div className="section">
      <div className="stats">
        <div className="stat">
          <b>{rows.length}</b>
          <span>open, across {venues.venues.length} venues</span>
        </div>
        <div className="stat">
          <b className={naked ? "alarm" : "up"}>{naked}</b>
          <span>with no working stop</span>
        </div>
        <div className="stat">
          <b>{emulated}</b>
          <span>stops held by the node, not the venue</span>
        </div>
        <div className="stat">
          <b className={external ? "alarm" : "up"}>{external}</b>
          <span>opened by no strategy of ours</span>
        </div>
      </div>
      <h3 className="heading">
        Open positions
        <span>every venue, from the record the node writes</span>
      </h3>
      {rows.length === 0 ? (
        <Empty>The record holds no open position.</Empty>
      ) : shown.length === 0 ? (
        <Empty>No open position matches that search.</Empty>
      ) : (
        <div className="scroll-x">
          <table className="grid stack">
            <thead>
              <tr>
                <th>Venue</th>
                <th>Strategy</th>
                <th>Instrument</th>
                <th>Side</th>
                <th className="r">Size</th>
                <th className="r">Entry</th>
                <th className="r">Stop</th>
                <th className="r">Opened</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((row) => (
                <tr key={row.position_id}>
                  <td data-label="Venue" className="dim">{row.venue}</td>
                  <td data-label="Strategy" className={row.external ? "alarm" : undefined}>
                    {row.strategy || "none recorded"}
                    {row.external && <div className="small">not opened by a rule</div>}
                    {!row.external && row.rule && <div className="dim small">{row.rule}</div>}
                  </td>
                  <td data-label="Instrument">{row.instrument.split(".")[0]}</td>
                  <td data-label="Side" className={row.side.toLowerCase() === "short" ? "down" : "up"}>
                    {row.side.toLowerCase()}
                  </td>
                  <td data-label="Size" className="r num">{row.quantity ?? "—"}</td>
                  <td data-label="Entry" className="r num dim">{row.entry ?? "—"}</td>
                  <td data-label="Stop" className={row.stop_held ? "r num" : "r num alarm"}>
                    {row.stop_held ? (row.stop ?? "—") : "none"}
                    {row.stop_held && <div className="dim small">{row.stop_held}</div>}
                  </td>
                  <td data-label="Opened" className="r num dim">{stamp(row.opened)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      )}
      <p className="note">
        The record keeps fills and no marks, so floating P&amp;L is not here: it is on the
        venue. An <b>emulated</b> stop is held by the node and sent as a market order when it
        triggers, so it protects only while the node is running. A Deriv contract&apos;s prices
        are the contract&apos;s, so read its stop against its own entry.
      </p>
    </div>
  );
}

/**
 * Rows the record still marks open that the node did not hold at its last
 * start and has not touched since: closed while it was down, or never closed in
 * the record. Listed apart and never counted as open.
 */
function Stale({ venues }: { venues: Venues }) {
  const rows = venues.venues.flatMap((venue) => venue.stale);
  if (rows.length === 0) return null;
  return (
    <div className="section">
      <h3 className="heading">
        Stale record
        <span>
          {rows.length} rows marked open that the node did not hold at its last start
          {venues.started ? ` (${stamp(venues.started)})` : ""}
        </span>
      </h3>
      <details>
        <summary className="note">Show them</summary>
        <div className="scroll-x">
          <table className="grid stack">
            <thead>
              <tr>
                <th>Venue</th>
                <th>Strategy</th>
                <th>Instrument</th>
                <th>Side</th>
                <th className="r">Opened</th>
              </tr>
            </thead>
            <tbody>
              {rows.map((row) => (
                <tr key={row.position_id}>
                  <td data-label="Venue" className="dim">{row.venue}</td>
                  <td data-label="Strategy">
                    <span className="clip clip-name" title={row.strategy}>
                      {row.strategy || "none recorded"}
                    </span>
                  </td>
                  <td data-label="Instrument">{row.instrument.split(".")[0]}</td>
                  <td data-label="Side" className="dim">{row.side.toLowerCase()}</td>
                  <td data-label="Opened" className="r num dim">{stamp(row.opened)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      </details>
      <p className="note">
        {venues.started == null
          ? "No node start is recorded yet, so no row can be vouched for; every one is listed here until the node next starts."
          : "The venue's own portfolio is the truth for these; the record lost their close."}
      </p>
    </div>
  );
}

/** The MT5 snapshot, the disagreements with the engine, and exposure against the caps. */
function Snapshot({ book, needle }: { book: Book; needle: string }) {
  const text = needle.trim().toLowerCase();
  // Only the rows are filtered. The figures above them are the book's, and a
  // count that moved with the search box would be a different claim.
  const shown = text
    ? book.positions.filter((row) =>
        `${row.symbol} ${row.feed} ${row.side}`.toLowerCase().includes(text),
      )
    : book.positions;

  if (!book.present) {
    return (
      <div className="hollow">
        <h2>No broker snapshot.</h2>
        <p>{book.message}</p>
        <p>
          Run it where the desk runs:{" "}
          <code>uv run python -m till_infinity.node.api.snapshot --every 30</code>. It reads two GET routes and
          writes a JSON file; the dashboard holds no credential and makes no outbound call.
        </p>
      </div>
    );
  }

  return (
    <>
      <div className="stats">
        <div className="stat">
          <b className={book.unprotected.length ? "alarm" : "up"}>
            {book.unprotected.length} of {book.positions.length}
          </b>
          <span>positions with no stop at the broker</span>
        </div>
        <div className="stat">
          <b className={book.stale ? "alarm" : undefined}>
            {book.age == null ? "unknown" : ago(book.age)}
          </b>
          <span>snapshot age{book.taken_at ? `, ${stamp(book.taken_at)}` : ""}</span>
        </div>
        <div className="stat">
          <b className={book.mismatches.length ? "alarm" : "up"}>{book.mismatches.length}</b>
          <span>broker-engine disagreements</span>
        </div>
        <div className="stat">
          <b>{book.engine_open}</b>
          <span>decisions the engine has not closed</span>
        </div>
        {book.account.equity != null && (
          <div className="stat">
            <b>{book.account.equity.toFixed(2)}</b>
            <span>equity, {book.account.currency || "account currency"}</span>
          </div>
        )}
      </div>

      {book.stale && (
        <p className="verdict verdict-thin">
          This snapshot is {book.age == null ? "of unknown age" : `${ago(book.age)} old`}. It is the
          last book the writer managed to read, not the book now.
        </p>
      )}

      <div className="section">
        <h3 className="heading">
          Open positions
          <span>from the broker</span>
        </h3>
        {book.positions.length === 0 ? (
          <Empty>The snapshot says the account is flat.</Empty>
        ) : shown.length === 0 ? (
          <Empty>No open position matches that search.</Empty>
        ) : (
          <div className="scroll-x">
          <table className="grid">
            <thead>
              <tr>
                <th>Symbol</th>
                <th>Side</th>
                <th className="r">Volume</th>
                <th className="r">Entry</th>
                <th className="r">Now</th>
                <th className="r">Stop</th>
                <th className="r">Target</th>
                <th className="r">Open P&amp;L</th>
                <th className="r">Opened</th>
              </tr>
            </thead>
            <tbody>
              {shown.map((row) => (
                <tr key={row.ticket || `${row.symbol}-${row.side}`}>
                  <td>{row.symbol}</td>
                  <td className={row.side === "sell" ? "down" : "up"}>{row.side}</td>
                  <td className="r num">{row.volume}</td>
                  <td className="r num dim">{row.entry ?? "—"}</td>
                  <td className="r num">{row.price ?? "—"}</td>
                  <td className={row.stop ? "r num" : "r num alarm"}>{row.stop ?? "none"}</td>
                  <td className="r num dim">{row.target ?? "—"}</td>
                  <td
                    className={`r num ${row.profit == null ? "dim" : row.profit >= 0 ? "up" : "down"}`}
                  >
                    {row.profit == null ? "—" : money(row.profit)}
                  </td>
                  <td className="r num dim">{row.opened == null ? "—" : stamp(row.opened)}</td>
                </tr>
              ))}
            </tbody>
          </table>
          </div>
        )}
      </div>

      <div className="section">
        <h3 className="heading">
          Broker against engine
          <span>matched on symbol and side</span>
        </h3>
        {book.mismatches.length === 0 ? (
          <Empty>The two agree on every open position.</Empty>
        ) : (
          <table className="grid">
            <thead>
              <tr>
                <th>Where</th>
                <th>Symbol</th>
                <th>Side</th>
                <th>What it means</th>
              </tr>
            </thead>
            <tbody>
              {book.mismatches.map((row, index) => (
                <tr key={`${row.where}-${row.symbol}-${index}`}>
                  <td className="alarm">{row.where}</td>
                  <td>{row.symbol}</td>
                  <td>{row.side || "—"}</td>
                  <td className="wrap">{row.detail}</td>
                </tr>
              ))}
            </tbody>
          </table>
        )}
        <p className="note">
          A journalled decision carries no ticket - only the close record does - so symbol and side
          is the strongest key the two records share, and two positions on one symbol and side
          collapse to a single comparison.
        </p>
      </div>

      <div className="section">
        <h3 className="heading">
          Exposure against the caps
          <span>ceilings from the desk&apos;s own settings</span>
        </h3>
        <table className="grid">
          <thead>
            <tr>
              <th>Cap</th>
              <th className="r">Used</th>
              <th className="r">Ceiling</th>
              <th>Unit</th>
              <th>Setting</th>
            </tr>
          </thead>
          <tbody>
            {book.caps.map((cap) => (
              <tr key={cap.name}>
                <td className={cap.binding ? "alarm" : undefined}>
                  {cap.name}
                  {cap.binding && " · binding"}
                </td>
                <td className={`r num ${cap.binding ? "alarm" : ""}`}>
                  {cap.used.toLocaleString("en-GB", { maximumFractionDigits: 2 })}
                </td>
                <td className="r num dim">
                  {cap.ceiling == null
                    ? "none set"
                    : cap.ceiling.toLocaleString("en-GB", { maximumFractionDigits: 2 })}
                </td>
                <td className="dim">{cap.unit}</td>
                <td className="wrap">{cap.note}</td>
              </tr>
            ))}
          </tbody>
        </table>
        {Object.keys(book.currencies).length > 0 && (
          <p className="note">
            Net by quote currency, in lots:{" "}
            {Object.entries(book.currencies)
              .map(([name, value]) => `${name} ${value >= 0 ? "+" : "−"}${Math.abs(value)}`)
              .join(", ")}
            . Swap does not cancel in a long/short basket - both sides pay - so a flat net is not a
            flat carry.
          </p>
        )}
      </div>
    </>
  );
}
