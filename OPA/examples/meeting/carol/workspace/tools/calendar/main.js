// Personal calendar. All inputs are values, with no filesystem or network APIs.
const minute = 60000, zone = 480 * minute;

function timestamp(value) {
  const n = Date.parse(value);
  if (!Number.isFinite(n)) throw Error("invalid timestamp");
  return n;
}
function display(n) {
  return new Date(n + zone).toISOString().slice(0, 19) + "+08:00";
}
function same(a,b) {
  return ["id","title","organizer","start","end"].every(k => a[k] === b[k])
      && JSON.stringify(a.participants) === JSON.stringify(b.participants);
}
function free(events, start, end, minutes, buffer) {
  const lo = timestamp(start), hi = timestamp(end);
  if (lo >= hi || hi-lo > 31*86400000) throw Error("invalid range");
  const list = events.map(e => [timestamp(e.start),timestamp(e.end) + buffer*minute])
    .sort((a,b) => a[0]-b[0]);
  const windows = [];
  let cursor = lo;
  function add(until) {
    if (until - cursor >= minutes * minute)
      windows.push({start:display(cursor),end:display(until)});
  }
  for (const [a,b] of list) {
    if (a >= hi) break;
    add(a);
    cursor = Math.max(cursor,b);
  }
  add(hi);
  return windows;
}
function invoke({owner, op, args, state, sender, confirmed, original, source}) {
  const events = state.events || [], buffer = state.buffer_minutes || 0;
  if (op === "month") {
    const [y,m] = args.month.split("-").map(Number);
    const lo = Date.UTC(y,m-1,1)-zone, hi = Date.UTC(y,m,1)-zone;
    const rows = events.filter(e => timestamp(e.start)<hi && timestamp(e.end)>lo)
      .map(e => ({...e,start:display(timestamp(e.start)),end:display(timestamp(e.end))}))
      .sort((a,b) => timestamp(a.start)-timestamp(b.start));
    return {result:{events:rows}};
  }
  if (op === "free")
    return {result:{owner,windows:free(events,args.start,args.end,args.minutes,buffer)}};
  if (!["book","accept","sync"].includes(op)) throw Error("unknown operation");
  const event = original;
  const {id,organizer,participants,start,end} = event;
  if (id !== args.id || !participants.includes(owner) || !participants.includes(organizer))
    throw Error("invalid proposal");
  if (op === "book") {
    if (organizer !== owner || !participants.every(p => p===owner || Object.hasOwn(confirmed,p)))
      return {result:{verified:false,status:"missing_consents"}};
  } else {
    if (organizer !== sender || organizer === owner) throw Error("invalid organizer");
    if (op === "sync" && source !== args.source_ref) throw Error("wrong receipt");
  }
  const existing = events.find(e => e.id === id);
  if (existing && !same(existing,event)) return {result:{available:false,status:"id_conflict"}};
  if (!existing && free(events,start,end,1,buffer).every(w => timestamp(w.start)>timestamp(start)
          || timestamp(w.end)<timestamp(end)))
    return {result:{available:false,status:"time_conflict"}};
  if (op === "accept") return {eligible:true,result:{available:true}};
  const stored = existing || {...event,owner,version:1};
  return {next:{...state,events:existing?events:events.concat([stored])},
          result:{event:stored,status:existing?"already_booked":"booked"}};
}
