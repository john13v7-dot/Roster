/* Client-side port of the creche_roster Python engine (engine.py, duties.py,
 * db_import.py, sample.py's Settings, parsing.py) so the Claude Artifact can
 * recompute the roster instantly in the browser on every staff/leave/transfer
 * change, instead of waiting for a Claude turn to rerun build_preview.py and
 * republish. Kept as a faithful, function-for-function translation of the
 * Python so the two stay in lockstep - see mobile/README.md for the rules
 * this implements. Dates are plain "YYYY-MM-DD" strings throughout (they
 * sort/compare correctly as strings, so no Date-object timezone pitfalls).
 */
(function (global) {
  'use strict';

  var SLOTS = ['early', 'mid1', 'mid2', 'late'];
  var ROLES = ['rotating', 'fixed', 'paired', 'static', 'vacant', 'blank'];
  var NDAYS = 5;
  var DAY_NAMES = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri'];
  var W_FAIR = 10.0;
  var W_RECENT = 3.0;

  // ---------------------------------------------------------------- utils
  function g(obj, key) { return (obj && obj[key]) || 0; }
  function sumAll(obj) {
    var s = 0;
    for (var k in obj) if (Object.prototype.hasOwnProperty.call(obj, k)) s += obj[k];
    return s;
  }
  function cmpArrays(a, b) {
    for (var i = 0; i < a.length; i++) {
      if (a[i] < b[i]) return -1;
      if (a[i] > b[i]) return 1;
    }
    return 0;
  }
  function minByKey(arr, keyFn) {
    var best = null, bestKey = null;
    for (var i = 0; i < arr.length; i++) {
      var x = arr[i], k = keyFn(x);
      if (best === null || cmpArrays(k, bestKey) < 0) { best = x; bestKey = k; }
    }
    return best;
  }
  function maxByKey(arr, keyFn) {
    var best = null, bestKey = null;
    for (var i = 0; i < arr.length; i++) {
      var x = arr[i], k = keyFn(x);
      if (best === null || cmpArrays(k, bestKey) > 0) { best = x; bestKey = k; }
    }
    return best;
  }
  function sortByKey(arr, keyFn) {
    return arr.map(function (x) { return [keyFn(x), x]; })
      .sort(function (a, b) { return cmpArrays(a[0], b[0]); })
      .map(function (p) { return p[1]; });
  }
  function pyRound(x) {
    var floor = Math.floor(x), diff = x - floor;
    if (diff < 0.5) return floor;
    if (diff > 0.5) return floor + 1;
    return (floor % 2 === 0) ? floor : floor + 1;
  }
  function cellKey(key, d) { return key + '@@' + d; }

  // ---------------------------------------------------------------- dates
  var MONTHS = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];
  var WD = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  function ymd(iso) {
    var p = iso.split('-');
    return { y: +p[0], m: +p[1], d: +p[2] };
  }
  function toEpochDay(iso) {
    var v = ymd(iso);
    return Math.floor(Date.UTC(v.y, v.m - 1, v.d) / 86400000);
  }
  function fromEpochDay(n) {
    var dt = new Date(n * 86400000);
    var y = dt.getUTCFullYear(), m = dt.getUTCMonth() + 1, d = dt.getUTCDate();
    return y + '-' + String(m).padStart(2, '0') + '-' + String(d).padStart(2, '0');
  }
  function addDays(iso, n) { return fromEpochDay(toEpochDay(iso) + n); }
  function weekday(iso) {
    var v = ymd(iso);
    var jsDay = new Date(Date.UTC(v.y, v.m - 1, v.d)).getUTCDay();
    return (jsDay + 6) % 7; // Monday = 0
  }
  function mondayOfWeek(iso) { return addDays(iso, -weekday(iso)); }
  function fmtDay(iso) {
    var v = ymd(iso);
    return WD[weekday(iso)] + ' ' + v.d + ' ' + MONTHS[v.m - 1];
  }
  function fmtDays(days) {
    var sorted = days.slice().sort();
    if (!sorted.length) return '';
    if (sorted.length <= 3) return sorted.map(fmtDay).join(', ');
    return fmtDay(sorted[0]) + ' to ' + fmtDay(sorted[sorted.length - 1]) + ', ' + sorted.length + ' days';
  }
  function ddMon(iso) {
    var v = ymd(iso);
    return String(v.d).padStart(2, '0') + ' ' + MONTHS[v.m - 1];
  }
  function weekLabel(days) {
    var y = ymd(days[days.length - 1]).y;
    return ddMon(days[0]) + ' – ' + ddMon(days[days.length - 1]) + ' ' + y;
  }
  function isOff(text) { return (text || '').trim().toUpperCase() === 'OFF'; }

  // ---------------------------------------------------------------- time
  function t12(minutes) {
    var h = Math.floor(minutes / 60) % 12; if (h === 0) h = 12;
    var m = minutes % 60;
    return h + ':' + String(m).padStart(2, '0');
  }
  function shiftLabel(shift) { return t12(shift.start) + ' – ' + t12(shift.end); }
  function mostCommonSlot(slots) {
    var c = {};
    slots.forEach(function (sl) { c[sl] = (c[sl] || 0) + 1; });
    return maxByKey(Object.keys(c), function (sl) { return [c[sl], SLOTS.indexOf(sl)]; });
  }

  // A whole-build fairness backstop, run once the entire roster is built.
  // See creche_roster/engine.py's _balance_protected_slots for the full
  // rationale (a room permanently squeezed down to very few chances at a
  // protected slot - early/late - can still lose one of those rare chances
  // to someone from an unconstrained room, purely because that week's
  // numbers happened to favour them). Looks at the finished build as a
  // whole: for anyone with zero of a protected slot across every week,
  // looks for another rotating person who can swap a whole clean week with
  // them, never touching a day with its own manual override, subject to
  // the donor keeping at least one of their own slot elsewhere, no new
  // same-day room clash, and neither person repeating their own adjacent
  // week (or, at week one, a seeded last_slot). Some builds have nobody who
  // can be freed this way - left as is, same as any other genuinely
  // unavoidable shortfall.
  function balanceProtectedSlots(weeks, byName, roomOf, period, hist, lastSlot, seedLastSlot, nOld) {
    var pool = [];
    for (var n in byName) if (byName[n].role === 'rotating') pool.push(n);
    var nWeeks = weeks.length;
    // Weeks on the newer rules plan their own fairness; this older pass only
    // looks at the weeks before them.
    if (nOld === undefined) nOld = nWeeks;

    function weekSlot(wi, name) {
      var week = weeks[wi];
      var cellsList = week.days.map(function (d) { return week.cells.get(cellKey(name, d)); });
      if (cellsList.some(function (c) { return !c || c.kind !== 'shift' || c.overridden; })) return null;
      var slotsSet = {};
      cellsList.forEach(function (c) { slotsSet[c.slot] = true; });
      var keys = Object.keys(slotsSet);
      return keys.length === 1 ? keys[0] : null;
    }

    function dominantSlot(wi, name) {
      var week = weeks[wi];
      var slots = week.days.map(function (d) { return week.cells.get(cellKey(name, d)); })
        .filter(function (c) { return c && c.kind === 'shift'; })
        .map(function (c) { return c.slot; });
      return slots.length ? mostCommonSlot(slots) : null;
    }

    function roomClashes(week, who, other, room, slot) {
      if (!room) return false;
      for (var name in byName) {
        if (name === who || name === other) continue;
        if (byName[name].room !== room) continue;
        for (var i = 0; i < week.days.length; i++) {
          var cell = week.cells.get(cellKey(name, week.days[i]));
          if (cell && cell.kind === 'shift' && cell.slot === slot) return true;
        }
      }
      return false;
    }

    function wouldRepeat(name, wi, slot) {
      var prev = wi > 0 ? dominantSlot(wi - 1, name) : seedLastSlot[name];
      if (prev === slot) return true;
      if (wi < nWeeks - 1 && dominantSlot(wi + 1, name) === slot) return true;
      return false;
    }

    function doSwap(wi, n, donor, target, nSlot) {
      var week = weeks[wi];
      week.days.forEach(function (d) {
        var nc = week.cells.get(cellKey(n, d));
        var dc = week.cells.get(cellKey(donor, d));
        week.cells.set(cellKey(n, d), { kind: 'shift', slot: target, text: dc.text, overridden: false, adjusted: false });
        week.cells.set(cellKey(donor, d), { kind: 'shift', slot: nSlot, text: nc.text, overridden: false, adjusted: false });
      });
      period[n][nSlot] = (period[n][nSlot] || 0) - NDAYS;
      period[n][target] = (period[n][target] || 0) + NDAYS;
      period[donor][target] = (period[donor][target] || 0) - NDAYS;
      period[donor][nSlot] = (period[donor][nSlot] || 0) + NDAYS;
      hist[n][nSlot] = (hist[n][nSlot] || 0) - NDAYS;
      hist[n][target] = (hist[n][target] || 0) + NDAYS;
      hist[donor][target] = (hist[donor][target] || 0) - NDAYS;
      hist[donor][nSlot] = (hist[donor][nSlot] || 0) + NDAYS;
      if (wi === nWeeks - 1) {
        lastSlot[n] = target;
        lastSlot[donor] = nSlot;
      }
    }

    ['early', 'late'].forEach(function (target) {
      var missing = pool.filter(function (n) {
        for (var wi = 0; wi < nOld; wi++) if (weekSlot(wi, n) === target) return false;
        return true;
      });
      missing.forEach(function (n) {
        var best = null;
        for (var wi = 0; wi < nOld; wi++) {
          var nSlot = weekSlot(wi, n);
          if (nSlot === null || nSlot === target) continue;
          var week = weeks[wi];
          var roomN = roomOf[n];
          for (var di = 0; di < pool.length; di++) {
            var donor = pool[di];
            if (donor === n || weekSlot(wi, donor) !== target) continue;
            var roomD = roomOf[donor];
            if (roomN && roomN === roomD) continue; // same room: not a real reassignment, skip rather than special-case it
            if (wouldRepeat(n, wi, target) || wouldRepeat(donor, wi, nSlot)) continue;
            var donorTotal = 0;
            for (var w2 = 0; w2 < nOld; w2++) if (weekSlot(w2, donor) === target) donorTotal++;
            if (donorTotal < 2) continue; // would just hand the donor a new zero-case
            if (roomClashes(week, n, donor, roomN, target) || roomClashes(week, donor, n, roomD, nSlot)) continue;
            var cost = (hist[n][target] || 0) + (hist[donor][nSlot] || 0);
            if (best === null || cost < best[0]) best = [cost, wi, donor, nSlot];
          }
        }
        if (best === null) return; // genuinely unavoidable
        doSwap(best[1], n, best[2], target, best[3]);
      });
    });
  }

  // ---------------------------------------------------------------- settings
  var SHIFTS = {
    early: { start: 450, end: 990 },   // 7:30 - 16:30
    mid1: { start: 480, end: 1020 },  // 8:00 - 17:00
    mid2: { start: 510, end: 1050 },  // 8:30 - 17:30
    late: { start: 540, end: 1080 },  // 9:00 - 18:00
  };
  function buildSettings(rosterStartIso) {
    return {
      title: 'STAFF ROSTER',
      roster_start: rosterStartIso,
      // 5, not 4: with 3-person opening/closing cover and the pair
      // covering one of those seats, only 2 extra opening + 2 extra
      // closing seats exist per week for the 9-person rotating pool to
      // share - over just 4 weeks that's 8 of each, one short of the 9
      // needed for everyone to land on both at least once. 5 weeks (10 of
      // each) is the shortest window where that's actually possible for
      // everybody, not just most.
      weeks: 5,
      floors: ['All'],
      shifts: SHIFTS,
      min_open: { All: 3 },
      min_close: { All: 3 },
      break_text: '10 MINS',
      day_headers: false,
      fallback_closer: 'Priscilla',
      // From this Monday the newer rules apply (age-group mix at 8:00/8:30,
      // strict cover, 9-week fairness window); earlier weeks are built exactly
      // as before.
      new_rules_start: '2026-11-09',
      younger_rooms: ['Toddlers Room', 'Preschoolers Room'],
      older_rooms: ['ECEC 1', 'ECEC 2'],
      fairness_weeks: 0, // 0 = worked out from the number of rotating staff (autoFairnessWeeks)
      // Days the creche is closed (a bank holiday): {isoDate: label}. Everyone
      // shows the label that day; no cover, pairing or room rule applies.
      closure_days: { '2026-10-26': 'Bank Holiday' },
    };
  }

  // ---------------------------------------------------------------- validate
  function validate(inputs) {
    var p = [];
    var s = inputs.settings;
    if (weekday(s.roster_start) !== 0) p.push('Settings: roster_start ' + s.roster_start + ' is not a Monday.');
    if (!(s.weeks >= 1 && s.weeks <= 12)) p.push('Settings: weeks must be between 1 and 12.');
    if (!s.floors || !s.floors.length) p.push('Settings: floors is empty.');
    if (!s.title) p.push('Settings: title is empty.');

    var shiftsOk = SLOTS.every(function (sl) { return !!s.shifts[sl]; });
    if (!shiftsOk) {
      p.push('Settings: every slot (early, mid1, mid2, late) needs a start and end time.');
    } else {
      SLOTS.forEach(function (sl) {
        if (s.shifts[sl].start >= s.shifts[sl].end) p.push('Settings: ' + sl + ' start must be before its end.');
      });
      var starts = SLOTS.map(function (sl) { return s.shifts[sl].start; });
      for (var i = 0; i < starts.length - 1; i++) {
        if (starts[i] >= starts[i + 1]) { p.push('Settings: start times must increase: early < mid1 < mid2 < late.'); break; }
      }
    }

    s.floors.forEach(function (f) {
      [['min_open', s.min_open], ['min_close', s.min_close]].forEach(function (pair) {
        var label = pair[0], table = pair[1];
        var v = table[f];
        if (v === undefined || v === null || v < 0) {
          p.push('Settings: ' + label + '_' + f.toLowerCase().replace(/ /g, '_') + ' must be a number, 0 or more.');
        }
      });
    });

    var names = new Set();
    var paired = [];
    inputs.staff.forEach(function (st) {
      if (ROLES.indexOf(st.role) === -1) {
        p.push("Staff: '" + st.name + "' has role '" + st.role + "'. Use one of: " + ROLES.join(', ') + '.');
        return;
      }
      if (s.floors.indexOf(st.floor) === -1) {
        p.push("Staff: '" + (st.name || st.role) + "' is on floor '" + st.floor + "', which is not in Settings floors (" + s.floors.join(', ') + ').');
      }
      if (st.role === 'vacant' || st.role === 'blank') return;
      if (!st.name) { p.push('Staff: a row has no name.'); return; }
      if (names.has(st.name.toLowerCase())) p.push("Staff: '" + st.name + "' appears more than once.");
      names.add(st.name.toLowerCase());
      if (st.role === 'paired') paired.push(st.name);
      if (st.role === 'fixed' && SLOTS.indexOf(st.fixed_slot) === -1) {
        p.push("Staff: '" + st.name + "' is fixed but has no valid slot (use early, mid1, mid2, late or a start time).");
      }
      if (st.start_date && st.end_date && st.end_date < st.start_date) {
        p.push("Staff: '" + st.name + "' has an End date before their Start date.");
      }
    });
    if (!(paired.length === 0 || paired.length === 2)) {
      p.push("Staff: exactly two people must have role 'paired' (or none). Found " + paired.length + '.');
    }

    if (s.fallback_closer) {
      if (!names.has(s.fallback_closer.toLowerCase())) {
        p.push("Settings: fallback_closer '" + s.fallback_closer + "' is not in the Staff tab.");
      } else if (paired.indexOf(s.fallback_closer) !== -1) {
        p.push("Settings: fallback_closer '" + s.fallback_closer + "' can't be one of the two paired staff.");
      }
    }

    var exact = {};
    inputs.staff.forEach(function (st) {
      if (st.role !== 'vacant' && st.role !== 'blank' && st.name) exact[st.name] = st;
    });
    inputs.leave.forEach(function (lv) {
      if (!(lv.name in exact)) p.push("Leave: '" + lv.name + "' is not in the Staff tab.");
      if (lv.end != null && lv.end < lv.start) p.push('Leave: ' + lv.name + ' ends before it starts.');
    });
    inputs.overrides.forEach(function (ov) {
      if (!(ov.name in exact)) {
        p.push("Overrides: '" + ov.name + "' is not in the Staff tab.");
      } else if (exact[ov.name].role === 'static') {
        if (!ov.text) p.push('Overrides: ' + ov.name + ' has own hours, so type the hours (e.g. 10:00 - 2:00) or OFF.');
      } else if (SLOTS.indexOf(ov.slot) === -1) {
        p.push('Overrides: ' + ov.name + ' has an unknown start time.');
      }
      if (ov.end != null && ov.end < ov.start) p.push('Overrides: ' + ov.name + ' ends before it starts.');
    });
    return p;
  }

  // ---------------------------------------------------------------- fairness cost
  function cost(hist, lastSlot, name, slot) {
    var h = hist[name] || {};
    var total = sumAll(h);
    var c = W_FAIR * g(h, slot) / (total + 1);
    if (lastSlot[name] === slot) c += W_RECENT;
    return c;
  }

  function assignWeeklyBase(members, preCounts, needOpen, needClose, hist, lastSlot, weekIndex, roomOf, takenByRoom, totalWeeks) {
    var remaining = members.slice();
    var result = {};
    roomOf = roomOf || {};
    takenByRoom = takenByRoom || {};
    // Snapshot before this pool claims anything of its own, so the later
    // swap passes can still tell "a non-rotating room-mate already has
    // this slot" apart from "one of our own picks already has it".
    var externalTaken = {};
    for (var re0 in takenByRoom) externalTaken[re0] = new Set(takenByRoom[re0]);

    // The rotation cycles through the whole pool once every members.length
    // weeks - fine for a build that long, but a short build never
    // completes even one full lap, so whoever's near the end of the staff
    // list only ever sees the least-favoured end of it. `totalWeeks` (the
    // build's own length) sets a second, shorter lap on top of the full
    // one so everyone gets a real turn at the front of a tie before the
    // build's over; the full-length lap only settles what's still tied
    // after that.
    function priority(n) {
      var idx = members.indexOf(n);
      var shortLen = Math.max(1, Math.min(totalWeeks || 1, members.length));
      var short = (((idx - weekIndex) % shortLen) + shortLen) % shortLen;
      var full = (((idx - weekIndex) % members.length) + members.length) % members.length;
      return [short, full];
    }
    function clashes(n, slot) {
      var room = roomOf[n];
      if (!room) return false;
      var set = takenByRoom[room];
      return !!(set && set.has(slot));
    }
    function claim(n, slot) {
      result[n] = slot;
      var room = roomOf[n];
      if (room) {
        if (!takenByRoom[room]) takenByRoom[room] = new Set();
        takenByRoom[room].add(slot);
      }
    }
    function take(slot, k) {
      var times = Math.min(k, remaining.length);
      for (var i = 0; i < times; i++) {
        var safe = remaining.filter(function (n) { return !clashes(n, slot); });
        var pool = safe.length ? safe : remaining;
        var n = minByKey(pool, function (n) {
          var p = priority(n);
          return [
            g(hist[n], 'early') + g(hist[n], 'late'),
            g(hist[n], slot),
            sumAll(hist[n]),
            lastSlot[n] === slot ? 1 : 0,
            p[0], p[1],
          ];
        });
        remaining = remaining.filter(function (x) { return x !== n; });
        claim(n, slot);
      }
    }

    var earlyK = Math.max(0, needOpen - g(preCounts, 'early'));
    var lateK = Math.max(0, needClose - g(preCounts, 'late'));
    earlyK = Math.min(earlyK, Math.max(0, remaining.length - lateK));
    take('early', earlyK);
    take('late', lateK);

    var order = sortByKey(remaining, function (n) {
      var p = priority(n);
      return [g(hist[n], 'mid1') + g(hist[n], 'mid2'), sumAll(hist[n]), p[0], p[1]];
    });
    var midCounts = { mid1: 0, mid2: 0 };
    order.forEach(function (n) {
      var options = ['mid1', 'mid2'].filter(function (sl) { return !clashes(n, sl); });
      if (!options.length) options = ['mid1', 'mid2'];
      var target = minByKey(options, function (sl) {
        return [g(hist[n], sl), midCounts[sl], lastSlot[n] === sl ? 1 : 0];
      });
      claim(n, target);
      midCounts[target] += 1;
    });

    resolveRoomClashes(result, roomOf, hist, lastSlot, externalTaken);
    avoidImmediateRepeats(result, roomOf, hist, lastSlot, externalTaken);
    return result;
  }

  // Start from what this floor's rotation would look like at full
  // strength (`idealBase` - everyone's slot as if this week's temporary
  // absences hadn't happened) and move as few people off it as actually
  // necessary to keep opening/closing cover met for who's really here.
  // See _patch_weekly_base's docstring in engine.py for the full
  // rationale - this is a straight port.

  // ---------------------------------------------------------------- newer rules (new_rules_start onwards)
  // Port of engine.py's _assign_weekly_base_v2/_fix_mid_mix - see the Python
  // docstrings. Integer costs, same scan order, so both engines agree.
  var N_CLASH = 1e6, N_MIX = 1e5, N_REPEAT = 300;

  function autoFairnessWeeks(nRotating, seatsOpen, seatsClose) {
    var n = Math.max(1, nRotating);
    for (var w = 1; w <= 4 * n; w++) {
      if ((Math.max(seatsOpen, 1) * w) % n === 0 && (Math.max(seatsClose, 1) * w) % n === 0) return w;
    }
    return 9;
  }

  function windowStats(recs, windowWeeks) {
    var o = 0, c = 0, wo = 0, wc = 0, mids = {};
    recs.slice(Math.max(0, recs.length - (windowWeeks - 1))).forEach(function (r) {
      if (r[0] === null) return;
      if (!r[1]) wo++;
      if (!r[2]) wc++;
      if (r[0] === 'early') o++;
      else if (r[0] === 'late') c++;
      else mids[r[0]] = (mids[r[0]] || 0) + 1;
    });
    return { o: o, c: c, wo: wo, wc: wc, mids: mids };
  }

  function midGroupCost(group, slot, roomOf, groupOf, externalTaken) {
    var cost = 0, rooms = {};
    group.forEach(function (n) {
      var r = roomOf[n];
      if (r) {
        rooms[r] = (rooms[r] || 0) + 1;
        if (externalTaken[r] && externalTaken[r].has(slot)) cost += N_CLASH;
      }
    });
    Object.keys(rooms).forEach(function (r) { if (rooms[r] > 1) cost += N_CLASH * (rooms[r] - 1); });
    if (group.length >= 2) {
      var kinds = {};
      group.forEach(function (n) { kinds[groupOf[n] || ''] = true; });
      if (!kinds.Y) cost += N_MIX;
      if (!kinds.O) cost += N_MIX;
    }
    return cost;
  }

  function copyTaken(t) {
    var out = {};
    for (var r in t) out[r] = new Set(t[r]);
    return out;
  }
  function pmod(a, m) { return ((a % m) + m) % m; }

  function assignWeeklyBaseV2(members, preCounts, needOpen, needClose, win, windowWeeks, lastSlot, weekIndex, roomOf, takenByRoom, groupOf) {
    var externalTaken = copyTaken(takenByRoom);
    var nMembers = members.length;
    var kO = Math.max(0, needOpen - g(preCounts, 'early'));
    var kC = Math.max(0, needClose - g(preCounts, 'late'));
    kO = Math.min(kO, Math.max(0, nMembers - kC));
    kC = Math.min(kC, Math.max(0, nMembers - kO));
    var nMid = nMembers - kO - kC;

    var stats = {}, weeksPresent = {};
    members.forEach(function (n) {
      var recs = win[n] || [];
      stats[n] = windowStats(recs, windowWeeks);
      weeksPresent[n] = recs.slice(Math.max(0, recs.length - (windowWeeks - 1))).filter(function (r) { return r[0] !== null; }).length;
    });
    var pen = {};
    function penKey(n, slot) { return n + '|' + slot; }

    var capO = Math.ceil((Math.max(kO, 1) * windowWeeks) / Math.max(1, nMembers));
    var capC = Math.ceil((Math.max(kC, 1) * windowWeeks) / Math.max(1, nMembers));
    var seats = [];
    var q;
    for (q = 0; q < kO; q++) seats.push('early');
    for (q = 0; q < kC; q++) seats.push('late');
    for (q = 0; q < nMid; q++) seats.push('mid');

    function seatCost(i, slot) {
      var n = members[i], st = stats[n];
      var base = Math.floor((1000 * (st.o + st.c)) / (weeksPresent[n] + 1));
      var cost;
      if (slot === 'early') cost = base + Math.floor((600 * st.o) / (st.wo + 1)) + (st.o >= capO ? N_MIX : 0);
      else cost = base + Math.floor((600 * st.c) / (st.wc + 1)) + (st.c >= capC ? N_MIX : 0);
      if (lastSlot[n] === slot) cost += N_REPEAT;
      var r = roomOf[n];
      if (r && externalTaken[r] && externalTaken[r].has(slot)) cost += N_CLASH;
      cost += pmod(i - weekIndex, Math.max(1, nMembers));
      cost += pen[penKey(n, slot)] || 0;
      return cost;
    }

    var picked = [];
    for (var attempt = 0; attempt < 8; attempt++) {
      var costM = members.map(function (n, i) {
        return seats.map(function (sl) { return sl === 'mid' ? 0 : seatCost(i, sl); });
      });
      var cols = minCostAssignment(costM);
      picked = cols.map(function (c) { return seats[c]; });
      var clash = null;
      ['early', 'late'].forEach(function (slot) {
        var seen = {};
        members.forEach(function (n) {
          var i = members.indexOf(n);
          if (picked[i] !== slot || !roomOf[n]) return;
          if (Object.prototype.hasOwnProperty.call(seen, roomOf[n])) clash = [n, slot];
          seen[roomOf[n]] = n;
        });
      });
      if (clash) { var kk = penKey(clash[0], clash[1]); pen[kk] = (pen[kk] || 0) + N_CLASH; continue; }
      var over = null;
      if (nMid >= 4) {
        ['Y', 'O'].forEach(function (kind) {
          if (over !== null) return;
          var have = [], used = [];
          members.forEach(function (n, i) { if (groupOf[n] === kind) { have.push(i); if (picked[i] !== 'mid') used.push(i); } });
          if (have.length - used.length < 2) {
            var worst = used[0], wk = null;
            used.forEach(function (i) {
              var key = [seatCost(i, picked[i]), i];
              if (wk === null || cmpArrays(key, wk) > 0) { wk = key; worst = i; }
            });
            over = worst;
          }
        });
      }
      if (over === null) break;
      ['early', 'late'].forEach(function (slot) {
        var kk2 = penKey(members[over], slot);
        pen[kk2] = (pen[kk2] || 0) + N_MIX;
      });
    }

    var result = {}, mids = [];
    members.forEach(function (n, i) { if (picked[i] === 'mid') mids.push(n); else result[n] = picked[i]; });

    if (mids.length) {
      var half = Math.floor(mids.length / 2);
      var sizes = [half, mids.length - half];
      if (weekIndex % 2) sizes.reverse();
      if (sizes[0] === sizes[1]) sizes = [sizes[0]];
      var best = null;
      sizes.forEach(function (size) {
        combos(mids.length, size).forEach(function (combo) {
          var g1 = combo.map(function (i) { return mids[i]; });
          var g2 = mids.filter(function (_, i) { return combo.indexOf(i) === -1; });
          var cost = midGroupCost(g1, 'mid1', roomOf, groupOf, externalTaken) + midGroupCost(g2, 'mid2', roomOf, groupOf, externalTaken);
          g1.forEach(function (n) { cost += 10 * (stats[n].mids.mid1 || 0) + (lastSlot[n] === 'mid1' ? N_REPEAT : 0); });
          g2.forEach(function (n) { cost += 10 * (stats[n].mids.mid2 || 0) + (lastSlot[n] === 'mid2' ? N_REPEAT : 0); });
          if (best === null || cost < best[0]) best = [cost, g1, g2];
        });
      });
      best[1].forEach(function (n) { result[n] = 'mid1'; });
      best[2].forEach(function (n) { result[n] = 'mid2'; });
    }
    return result;
  }

  // itertools.combinations(range(n), k), in the same (lexicographic) order
  function combos(n, k) {
    var out = [], cur = [];
    (function rec(start) {
      if (cur.length === k) { out.push(cur.slice()); return; }
      for (var i = start; i < n; i++) { cur.push(i); rec(i + 1); cur.pop(); }
    })(0);
    return out;
  }

  function fixMidMix(result, roomOf, groupOf, externalTaken) {
    var ones = Object.keys(result).filter(function (n) { return result[n] === 'mid1'; });
    var twos = Object.keys(result).filter(function (n) { return result[n] === 'mid2'; });
    function total(a, b) {
      return midGroupCost(a, 'mid1', roomOf, groupOf, externalTaken) + midGroupCost(b, 'mid2', roomOf, groupOf, externalTaken);
    }
    var cur = total(ones, twos);
    if (cur === 0) return;
    var best = [cur, null];
    ones.forEach(function (a) {
      twos.forEach(function (b) {
        var c = total(ones.filter(function (x) { return x !== a; }).concat([b]), twos.filter(function (x) { return x !== b; }).concat([a]));
        if (c < best[0]) best = [c, [a, b]];
      });
    });
    if (best[1]) { result[best[1][0]] = 'mid2'; result[best[1][1]] = 'mid1'; }
  }

  function patchWeeklyBase(members, idealBase, preCounts, needOpen, needClose, hist, lastSlot, weekIndex, roomOf, takenByRoom, totalWeeks, fillGaps) {
    if (fillGaps === undefined) fillGaps = true;
    roomOf = roomOf || {};
    var takenCopy = {};
    for (var r0 in (takenByRoom || {})) takenCopy[r0] = new Set(takenByRoom[r0]);
    var externalTaken = {};
    for (var r1 in takenCopy) externalTaken[r1] = new Set(takenCopy[r1]);

    var result = {};
    var displaced = [];
    members.forEach(function (n) {
      if (!(n in idealBase)) return;
      var slot = idealBase[n];
      var room = roomOf[n];
      if (room && externalTaken[room] && externalTaken[room].has(slot)) {
        displaced.push(n);
        return;
      }
      result[n] = slot;
      if (room) {
        if (!takenCopy[room]) takenCopy[room] = new Set();
        takenCopy[room].add(slot);
      }
    });

    displaced.forEach(function (n) {
      var room = roomOf[n];
      var options = SLOTS.filter(function (sl) { return !(room && takenCopy[room] && takenCopy[room].has(sl)); });
      if (!options.length) options = SLOTS.slice();
      var target = minByKey(options, function (sl) {
        return [g(hist[n], sl), sumAll(hist[n]), lastSlot[n] === sl ? 1 : 0];
      });
      result[n] = target;
      if (room) {
        if (!takenCopy[room]) takenCopy[room] = new Set();
        takenCopy[room].add(target);
      }
    });

    var need = { early: needOpen, late: needClose };
    (fillGaps ? ['early', 'late'] : []).forEach(function (target) {
      while (g(preCounts, target) + Object.values(result).filter(function (s) { return s === target; }).length < need[target]) {
        var cnt = {};
        Object.values(result).forEach(function (s) { cnt[s] = (cnt[s] || 0) + 1; });
        var donors = Object.keys(result).filter(function (n) {
          var cur = result[n];
          if (cur === target) return false;
          if (cur in need && g(preCounts, cur) + (cnt[cur] || 0) <= need[cur]) return false;
          return true;
        });
        if (!donors.length) break;
        var safe = donors.filter(function (n) {
          return !(roomOf[n] && takenCopy[roomOf[n]] && takenCopy[roomOf[n]].has(target));
        });
        var pool = safe.length ? safe : donors;
        var n = minByKey(pool, function (n) {
          var idx = members.indexOf(n);
          var shortLen = Math.max(1, Math.min(totalWeeks || 1, members.length));
          var pShort = (((idx - weekIndex) % shortLen) + shortLen) % shortLen;
          var pFull = (((idx - weekIndex) % members.length) + members.length) % members.length;
          return [
            ['mid1', 'mid2'].indexOf(result[n]) !== -1 ? 0 : 1,
            g(hist[n], 'early') + g(hist[n], 'late'),
            g(hist[n], target),
            sumAll(hist[n]),
            lastSlot[n] === target ? 1 : 0,
            pShort, pFull,
          ];
        });
        var old = result[n];
        var oldRoom = roomOf[n];
        if (oldRoom && takenCopy[oldRoom]) takenCopy[oldRoom].delete(old);
        result[n] = target;
        var newRoom = roomOf[n];
        if (newRoom) {
          if (!takenCopy[newRoom]) takenCopy[newRoom] = new Set();
          takenCopy[newRoom].add(target);
        }
      }
    });

    resolveRoomClashes(result, roomOf, hist, lastSlot, externalTaken);
    return result;
  }

  function roomClashFree(assignment, roomOf, externalTaken) {
    var seen = new Set();
    if (externalTaken) {
      for (var room in externalTaken) {
        externalTaken[room].forEach(function (slot) { seen.add(room + '|' + slot); });
      }
    }
    for (var n in assignment) {
      var slot = assignment[n];
      var room = roomOf[n];
      if (!room) continue;
      var key = room + '|' + slot;
      if (seen.has(key)) return false;
      seen.add(key);
    }
    return true;
  }

  function resolveRoomClashes(result, roomOf, hist, lastSlot, externalTaken) {
    lastSlot = lastSlot || {};
    for (var iter = 0; iter < 20; iter++) {
      var clash = null;
      var seen = {};
      for (var n in result) {
        var slot = result[n];
        var room = roomOf[n];
        if (!room) continue;
        var key = room + '|' + slot;
        if (key in seen) { clash = [n, seen[key]]; break; }
        seen[key] = n;
      }
      if (!clash) return;

      var best = null;
      clash.forEach(function (mover) {
        var cur = result[mover];
        // Fixed, alphabetical order rather than whatever order `result`
        // happens to hold - opening/closing seats are always claimed
        // before the flexible ones, so iterating in that order would let
        // whoever got picked first for opening or closing also win every
        // tied swap, quietly undoing the fairness that pick was for.
        Object.keys(result).sort().forEach(function (other) {
          var oslot = result[other];
          if (other === mover || oslot === cur || roomOf[other] === roomOf[mover]) return;
          var trial = Object.assign({}, result);
          trial[mover] = oslot; trial[other] = cur;
          // externalTaken catches a swap that would hand `mover` (or
          // `other`) the exact slot a non-rotating room-mate (e.g. the
          // paired staff) already has - they never appear in `result`
          // itself, so an internal-only clash check would miss it.
          if (!roomClashFree(trial, roomOf, externalTaken)) return;
          var c = g(hist[mover], oslot) + g(hist[other], cur);
          if (lastSlot[mover] === oslot) c += W_RECENT;
          if (lastSlot[other] === cur) c += W_RECENT;
          if (best === null || c < best[0]) best = [c, mover, other, oslot, cur];
        });
      });
      if (best === null) return;
      result[best[1]] = best[3];
      result[best[2]] = best[4];
    }
  }

  // A last pass on top of resolveRoomClashes: cover and same-room clashes
  // are settled by then, but the least-done-first pass only ever treats a
  // straight repeat of someone's own last-week slot as a weak, final
  // tie-break - not strong enough when the rest of the ranking already
  // points at the same person again. So make a second, explicit pass just
  // for that: whoever's still sitting on exactly their own last-week slot
  // trades with whoever it costs least to trade with, as long as that
  // doesn't just hand the same problem to the other end of the swap or
  // introduce a same-room clash. Purely a swap between two already-
  // assigned people, so it can't change how many people land on any slot.
  function avoidImmediateRepeats(result, roomOf, hist, lastSlot, externalTaken) {
    var names = Object.keys(result).sort();
    var stuck = {};
    for (var iter = 0; iter < names.length; iter++) {
      var n = names.find(function (x) { return !stuck[x] && lastSlot[x] === result[x]; });
      if (!n) return;
      var cur = result[n];
      var best = null;
      names.slice().sort().forEach(function (other) {
        var oslot = result[other];
        if (other === n || oslot === cur || lastSlot[other] === cur) return;
        var trial = Object.assign({}, result);
        trial[n] = oslot; trial[other] = cur;
        if (!roomClashFree(trial, roomOf, externalTaken)) return;
        var c = g(hist[n], oslot) + g(hist[other], cur);
        if (best === null || c < best[0]) best = [c, other, oslot];
      });
      if (best === null) { stuck[n] = true; continue; }
      result[best[1]] = cur;
      result[n] = best[2];
    }
  }

  function choosePair(a, b, presentA, presentB, hist, lastSlot) {
    function share(name, slot) { return g(hist[name], slot) / (sumAll(hist[name]) + 1); }
    if (!presentA && !presentB) return {};
    if (presentA && presentB) {
      var ea = share(a, 'early'), eb = share(b, 'early');
      var aEarly;
      if (Math.abs(ea - eb) > 1e-9) {
        aEarly = ea < eb;
      } else {
        var la = lastSlot[a], lb = lastSlot[b];
        if (la === 'late' && lb !== 'late') aEarly = true;
        else if (lb === 'late' && la !== 'late') aEarly = false;
        else if (la === 'early' && lb !== 'early') aEarly = false;
        else if (lb === 'early' && la !== 'early') aEarly = true;
        else aEarly = true;
      }
      var out = {};
      if (aEarly) { out[a] = 'early'; out[b] = 'late'; } else { out[a] = 'late'; out[b] = 'early'; }
      return out;
    }
    // Only one of them works this week: the pairing is suspended. Whoever's
    // in always opens (7:30) automatically - not a fairness pick, and not
    // something that needs a manual override to hold.
    var who = presentA ? a : b;
    var out2 = {}; out2[who] = 'early'; return out2;
  }

  // ---------------------------------------------------------------- daily repair/checks
  // Longest run of days one person covers for the same absence (a 5-day absence is
  // then split between two people, each on consecutive days).
  var COVER_BLOCK_MAX = 3;
  function needs(floor, s) { return { early: s.min_open[floor], late: s.min_close[floor] }; }

  function wouldClash(n, targetSlot, slotOf, roomOf) {
    var room = roomOf ? roomOf[n] : null;
    if (!room) return false;
    for (var other in slotOf) {
      if (other !== n && roomOf[other] === room && slotOf[other] === targetSlot) return true;
    }
    return false;
  }

  function repairFloor(d, floor, slotOf, overridden, byName, s, costFn, checks, wi, need, roomOf, adjusted, newRules, coverCount, recent, lookahead) {
    need = need || needs(floor, s);
    var floorNames = Object.keys(slotOf).filter(function (n) { return byName[n].floor === floor; });
    ['early', 'late'].forEach(function (target) {
      while (true) {
        var cnt = {};
        floorNames.forEach(function (n) { cnt[slotOf[n]] = (cnt[slotOf[n]] || 0) + 1; });
        if ((cnt[target] || 0) >= need[target]) break;
        var donors = [];
        floorNames.forEach(function (n) {
          if (byName[n].role !== 'rotating' || overridden.has(n)) return;
          var cur = slotOf[n];
          if (cur === target) return;
          if ((cur in need) && (cnt[cur] || 0) <= need[cur]) return;
          donors.push(n);
        });
        if (!donors.length) break;
        var safeDonors = donors.filter(function (n) { return !wouldClash(n, target, slotOf, roomOf); });
        var pool = safeDonors.length ? safeDonors : donors;
        if (newRules) {
          // Strict cover: 8:00 covers a missing opener, 8:30 a missing
          // closer; shared out, turning over each day; anything else is a
          // last resort and says so.
          var pref = target === 'early' ? 'mid1' : 'mid2';
          var otherMid = target === 'early' ? 'mid2' : 'mid1';
          var ord = toEpochDay(d) + 719163;
          // Cover days must not be scattered. Whoever covered yesterday keeps it
          // (up to COVER_BLOCK_MAX days in a row), then it passes to someone who
          // has not covered this week; a person who has already had their block
          // is only used again when nobody else is free. Someone who opens/closes
          // next week is not picked for a new block.
          var last = (recent && recent[floor + '|' + target]) || {};
          var nextMonday = addDays(d, 7 - ((new Date(d + 'T00:00:00').getDay() + 6) % 7));
          pool = sortByKey(pool, function (n) {
            var rec = last[n];
            var grp = !rec ? 1 : (rec[1] === ord - 1 && rec[2] < COVER_BLOCK_MAX ? 0 : 2);
            return [
              grp,
              ((lookahead && lookahead[n] && lookahead[n][nextMonday]) === target) ? 1 : 0,
              slotOf[n] === pref ? 0 : slotOf[n] === otherMid ? 1 : 2,
              (coverCount && coverCount[n]) || 0,
              pmod(floorNames.indexOf(n) - ord, Math.max(1, floorNames.length)),
              costFn(n, target),
            ];
          });
        } else {
          pool = sortByKey(pool, function (n) {
            return [
              (slotOf[n] === 'mid1' || slotOf[n] === 'mid2') ? 0 : 1,
              costFn(n, target),
              floorNames.indexOf(n),
            ];
          });
        }
        var n = pool[0];
        var old = slotOf[n];
        slotOf[n] = target;
        if (adjusted) adjusted.add(n);
        if (newRules && recent) {
          var rmap = (recent[floor + '|' + target] = recent[floor + '|' + target] || {});
          var dOrd = toEpochDay(d) + 719163, rrec = rmap[n];
          if (rrec && rrec[1] === dOrd - 1) { rrec[1] = dOrd; rrec[2] += 1; }
          else if (!rrec || rrec[1] !== dOrd) rmap[n] = [dOrd, dOrd, 1];
        }
        if (newRules && coverCount) {
          coverCount[n] = (coverCount[n] || 0) + 1;
          if (old !== (target === 'early' ? 'mid1' : 'mid2')) {
            checks.push({
              level: 'WARNING', rule: 'Cover (last resort)',
              message: n + ' moved from ' + t12(s.shifts[old].start) + ' to ' + t12(s.shifts[target].start) + ' on ' +
                fmtDay(d) + ': nobody on the usual cover shift was free.',
              day: d, week: wi,
            });
          }
        }
        var what = target === 'early' ? 'opening' : 'closing';
        checks.push({
          level: 'INFO', rule: 'Cover adjusted',
          message: n + ' moved from ' + t12(s.shifts[old].start) + ' to ' + t12(s.shifts[target].start) +
            ' on ' + fmtDay(d) + ' to keep ' + floor + ' ' + what + ' cover.',
          day: d, week: wi,
        });
      }
    });
  }

  function capLateForFallback(d, floor, slotOf, overridden, byName, s, need, costFn, checks, wi, fb, roomOf, adjusted) {
    var target = need ? need.late : undefined;
    if (target === undefined || target === null) return;
    var floorNames = Object.keys(slotOf).filter(function (n) { return byName[n].floor === floor; });
    var otherSlots = SLOTS.filter(function (sl) { return sl !== 'late'; });
    while (true) {
      var cnt = {};
      floorNames.forEach(function (n) { cnt[slotOf[n]] = (cnt[slotOf[n]] || 0) + 1; });
      if ((cnt.late || 0) <= target) break;
      var candidates = floorNames.filter(function (n) {
        return slotOf[n] === 'late' && byName[n].role === 'rotating' && !overridden.has(n);
      });
      if (!candidates.length) break;
      var slotCounts = {};
      floorNames.forEach(function (n) { slotCounts[slotOf[n]] = (slotCounts[slotOf[n]] || 0) + 1; });
      var options = [];
      candidates.forEach(function (n) {
        otherSlots.forEach(function (sl) { if (!wouldClash(n, sl, slotOf, roomOf)) options.push([n, sl]); });
      });
      if (!options.length) {
        candidates.forEach(function (n) { otherSlots.forEach(function (sl) { options.push([n, sl]); }); });
      }
      var pick = minByKey(options, function (ns) { return [slotCounts[ns[1]] || 0, costFn(ns[0], ns[1])]; });
      var n = pick[0], moveTo = pick[1];
      var old = slotOf[n];
      slotOf[n] = moveTo;
      if (adjusted) adjusted.add(n);
      checks.push({
        level: 'INFO', rule: 'Cover adjusted',
        message: n + ' moved from ' + t12(s.shifts[old].start) + ' to ' + t12(s.shifts[moveTo].start) +
          ' on ' + fmtDay(d) + ' so closing stays at ' + (target + 1) + ' with ' + fb + ' covering, not more.',
        day: d, week: wi,
      });
    }
  }

  function checkFloor(d, floor, slotOf, byName, s, checks, wi, need) {
    need = need || needs(floor, s);
    var cnt = {};
    for (var n in slotOf) if (byName[n].floor === floor) cnt[slotOf[n]] = (cnt[slotOf[n]] || 0) + 1;
    [['early', 'Opening cover', 'opening'], ['late', 'Closing cover', 'closing']].forEach(function (t) {
      var slot = t[0], rule = t[1], what = t[2];
      if (need[slot] > 0 && (cnt[slot] || 0) < need[slot]) {
        checks.push({
          level: 'BREACH', rule: rule,
          message: floor + ' ' + what + ': ' + (cnt[slot] || 0) + ' on the ' + t12(s.shifts[slot].start) +
            ' start, minimum is ' + need[slot] + ' (' + fmtDay(d) + ').',
          day: d, week: wi,
        });
      }
    });
  }

  function checkRooms(d, slotOf, roomOf, shifts, checks, wi) {
    var byRoom = {};
    for (var name in slotOf) {
      var slot = slotOf[name];
      var room = roomOf[name];
      if (!room) continue;
      if (!byRoom[room]) byRoom[room] = {};
      if (!byRoom[room][slot]) byRoom[room][slot] = [];
      byRoom[room][slot].push(name);
    }
    for (var r in byRoom) {
      for (var sl in byRoom[r]) {
        var names = byRoom[r][sl];
        if (names.length > 1) {
          var sorted = names.slice().sort();
          checks.push({
            level: 'BREACH', rule: 'Room clash',
            message: r + ': ' + sorted.join(', ') + ' are all on the ' + t12(shifts[sl].start) +
              ' start on ' + fmtDay(d) + " - same-room staff can't share a shift.",
            day: d, week: wi,
          });
        }
      }
    }
  }

  function reportPairing(pair, days, cells, leaveKind, ignoredOverride, checks, wi, closure) {
    var a = pair[0], b = pair[1];
    var suspended = {};
    var bothAway = [];
    days.forEach(function (d) {
      if (closure && closure[d]) return;
      var la = leaveKind(a, d), lb = leaveKind(b, d);
      if (!la && !lb) {
        var sa = cells.get(cellKey(a, d)).slot, sb = cells.get(cellKey(b, d)).slot;
        var ok = (sa === 'early' && sb === 'late') || (sa === 'late' && sb === 'early');
        if (!ok) {
          checks.push({ level: 'BREACH', rule: 'Pairing rule', message: a + ' and ' + b + ' are not complementary on ' + fmtDay(d) + '.', day: d, week: wi });
        }
      } else if (la && !lb) {
        (suspended[a] = suspended[a] || []).push(d);
      } else if (lb && !la) {
        (suspended[b] = suspended[b] || []).push(d);
      } else {
        bothAway.push(d);
      }
    });
    if (bothAway.length) {
      checks.push({
        level: 'WARNING', rule: 'Pairing policy',
        message: a + ' and ' + b + ' are both away on ' + fmtDays(bothAway) + ' — policy says they should never be away at the same time. Double-check that leave.',
        day: null, week: wi,
      });
    }
    for (var absent in suspended) {
      var ds = suspended[absent];
      var partner = absent === a ? b : a;
      var overriddenDays = ds.filter(function (d) { return cells.get(cellKey(partner, d)).overridden; });
      if (!overriddenDays.length) {
        checks.push({
          level: 'INFO', rule: 'Pairing suspended',
          message: absent + ' is away: ' + fmtDays(ds) + '. ' + partner + ' opens (7:30) automatically.',
          day: null, week: wi,
        });
      } else if (overriddenDays.length < ds.length) {
        checks.push({
          level: 'INFO', rule: 'Pairing suspended',
          message: absent + ' is away: ' + fmtDays(ds) + '. ' + partner + ' opens (7:30) automatically, except ' + fmtDays(overriddenDays) + ' where a manual start time is set in Overrides.',
          day: null, week: wi,
        });
      } else {
        checks.push({
          level: 'INFO', rule: 'Pairing suspended',
          message: absent + ' is away: ' + fmtDays(ds) + '. ' + partner + "'s start time is set manually in Overrides.",
          day: null, week: wi,
        });
      }
    }
    for (var name in ignoredOverride) {
      var ds2 = ignoredOverride[name];
      var partner2 = name === a ? b : a;
      checks.push({
        level: 'INFO', rule: 'Override ignored',
        message: 'Override for ' + name + ' ignored on ' + fmtDays(ds2) + ' because ' + partner2 + ' is working: the pairing rule applies. You can delete or end that Overrides row.',
        day: null, week: wi,
      });
    }
  }

  // ---------------------------------------------------------------- build_roster
  function buildRoster(inputs) {
    var problems = validate(inputs);
    if (problems.length) {
      var e = new Error(problems.join('\n'));
      e.problems = problems;
      e.isInputError = true;
      throw e;
    }

    var s = inputs.settings;
    var staffKeys = [];
    inputs.staff.forEach(function (st, i) {
      var key = (st.role !== 'vacant' && st.role !== 'blank') ? st.name : (st.role + '#' + i);
      staffKeys.push([key, st]);
    });
    var working = staffKeys.filter(function (ks) { return ['rotating', 'fixed', 'paired', 'static'].indexOf(ks[1].role) !== -1; });
    var byName = {};
    working.forEach(function (ks) { byName[ks[1].name] = ks[1]; });
    var pair = working.filter(function (ks) { return ks[1].role === 'paired'; }).map(function (ks) { return ks[1].name; });

    var roomOf = {};
    for (var n in byName) if (byName[n].room) roomOf[n] = byName[n].room;

    var groupOf = {};
    for (var ng in byName) {
      var rm = byName[ng].room;
      groupOf[ng] = (s.younger_rooms || []).indexOf(rm) !== -1 ? 'Y' : (s.older_rooms || []).indexOf(rm) !== -1 ? 'O' : null;
    }
    // Newer rules only: each rotating person's slot per week, oldest first,
    // starting with the archived weeks before this roster, and how many days
    // each person has been moved to cover this build.
    var win = {};
    for (var nw in byName) {
      if (byName[nw].role !== 'rotating') continue;
      win[nw] = ((inputs.prior_slots || {})[nw] || []).map(function (sl) { return [sl, false, false]; });
    }
    var coverCount = {};
    var joined = {};
    var nRotating = 0, nPair = 0;
    for (var nr in byName) { if (byName[nr].role === 'rotating') nRotating++; if (byName[nr].role === 'paired') nPair++; }
    var windowWeeks = s.fairness_weeks || autoFairnessWeeks(
      nRotating, s.min_open[s.floors[0]] - (nPair ? 1 : 0), s.min_close[s.floors[0]] - (nPair ? 1 : 0)
    );
    function preRot(name, d) {
      var st = byName[name];
      return !!(st && st.role === 'rotating' && st.rotate_from && d < st.rotate_from);
    }
    var newStart = s.new_rules_start || null;
    var nOldWeeks = 0;
    for (var wo = 0; wo < s.weeks; wo++) {
      if (!(newStart && addDays(s.roster_start, wo * 7) >= newStart)) nOldWeeks++;
    }

    var hist = {};
    for (var n2 in byName) hist[n2] = Object.assign({}, inputs.history[n2] || {});
    var period = {};
    for (var n3 in byName) period[n3] = {};
    var lastSlot = {};
    for (var n4 in inputs.last_slot) if (n4 in byName) lastSlot[n4] = inputs.last_slot[n4];

    var checks = [];
    var weeks = [];

    function leaveKind(name, d) {
      if (s.closure_days && s.closure_days[d]) return s.closure_days[d]; // closed for everyone
      var st = byName[name];
      if (st) {
        if (st.start_date && d < st.start_date) return 'Not yet started';
        if (st.end_date && d > st.end_date) return 'Left';
      }
      for (var i = 0; i < inputs.leave.length; i++) {
        var lv = inputs.leave[i];
        if (lv.name === name && lv.start <= d && (lv.end == null || d <= lv.end)) return lv.kind;
      }
      return null;
    }
    // Like leaveKind, but a leave request with a known end date doesn't
    // count - only employment boundaries and open-ended leave do. Used
    // only to work out who else's slot moved *because of* someone's
    // temporary leave, for the "changed to cover" highlight - never for
    // what's actually scheduled. Open-ended leave (no return date) is the
    // team's new normal for this build, not a one-off to compare against,
    // so it stays a real absence here too, same as leaveKind.
    function creditedKind(name, d) {
      var st = byName[name];
      if (st) {
        if (st.start_date && d < st.start_date) return 'Not yet started';
        if (st.end_date && d > st.end_date) return 'Left';
      }
      for (var i = 0; i < inputs.leave.length; i++) {
        var lv = inputs.leave[i];
        if (lv.name === name && lv.start <= d && lv.end == null) return lv.kind;
      }
      return null;
    }
    function ovCovers(ov, d) { return ov.start <= d && (ov.end == null || d <= ov.end); }
    function overrideSlot(name, d) {
      var found = null;
      inputs.overrides.forEach(function (ov) { if (ov.name === name && ovCovers(ov, d) && ov.slot) found = ov.slot; });
      return found;
    }
    function overrideText(name, d) {
      var found = null;
      inputs.overrides.forEach(function (ov) { if (ov.name === name && ovCovers(ov, d) && ov.text) found = ov.text; });
      return found;
    }
    // True if the override in effect for this person on this day has a
    // known end date - a temporary, one-off adjustment, as opposed to an
    // open-ended standing pin (e.g. the paired person's permanent early
    // slot). Only the former counts toward the "changed today" highlight.
    function boundedOverride(name, d) {
      var found = null;
      inputs.overrides.forEach(function (ov) { if (ov.name === name && ovCovers(ov, d) && (ov.slot || ov.text)) found = ov; });
      return found !== null && found.end != null;
    }
    function effectiveOverride(name, d) {
      var ov = overrideSlot(name, d);
      if (ov && byName[name].role === 'paired') {
        var partner = name === pair[0] ? pair[1] : pair[0];
        if (!leaveKind(partner, d)) return [null, true];
      }
      return [ov, false];
    }
    function costFn(name, slot) { return cost(hist, lastSlot, name, slot); }

    // A week the creche is closed on every day does not use up anyone's turn:
    // the rotation, the fairness memory and the tie-break order carry on from
    // the last open week when it reopens. rotWi counts open weeks.
    var rotWi = 0;
    for (var wi = 0; wi < s.weeks; wi++) {
      var monday = addDays(s.roster_start, wi * 7);
      var days = [];
      for (var i = 0; i < NDAYS; i++) days.push(addDays(monday, i));
      var recentCover = {}; // who covered earlier this week, per floor and cover slot
      var fullyClosed = days.every(function (d) { return s.closure_days && s.closure_days[d]; });
      var present = {};
      for (var n5 in byName) present[n5] = days.filter(function (d) { return !leaveKind(n5, d) && !preRot(n5, d); });
      var newRules = !!(newStart && monday >= newStart);
      // A room move applies from its date; weeks before it keep the old room.
      for (var nrm in byName) {
        var srm = byName[nrm];
        if (!srm.room_from) continue;
        var r0 = monday >= srm.room_from ? srm.room : srm.prev_room;
        if (r0) roomOf[nrm] = r0; else delete roomOf[nrm];
        groupOf[nrm] = (s.younger_rooms || []).indexOf(r0) !== -1 ? 'Y' : (s.older_rooms || []).indexOf(r0) !== -1 ? 'O' : null;
      }
      // A person who joins the rotation this week starts at the team's average
      // (not at zero, which would make them the most "owed").
      for (var nj in byName) {
        var sj = byName[nj];
        if (sj.role !== 'rotating' || !sj.rotate_from || joined[nj] || monday < sj.rotate_from) continue;
        joined[nj] = true;
        var others = Object.keys(byName).filter(function (o) {
          return byName[o].role === 'rotating' && o !== nj && Object.prototype.hasOwnProperty.call(win, o) && !preRot(o, monday);
        });
        if (others.length) {
          SLOTS.forEach(function (sl) {
            hist[nj][sl] = pyRound(others.reduce(function (sum, o) { return sum + g(hist[o], sl); }, 0) / others.length);
          });
          var sts = others.map(function (o) { return windowStats(win[o], windowWeeks); });
          var avg = function (fn) { return pyRound(sts.reduce(function (sum, x) { return sum + fn(x); }, 0) / others.length); };
          var aO = avg(function (x) { return x.o; }), aC = avg(function (x) { return x.c; });
          var aM1 = avg(function (x) { return x.mids.mid1 || 0; }), aM2 = avg(function (x) { return x.mids.mid2 || 0; });
          var synth = [], qi;
          for (qi = 0; qi < aO; qi++) synth.push(['early', false, false]);
          for (qi = 0; qi < aM1; qi++) synth.push(['mid1', false, false]);
          for (qi = 0; qi < aC; qi++) synth.push(['late', false, false]);
          for (qi = 0; qi < aM2; qi++) synth.push(['mid2', false, false]);
          win[nj] = synth;
        }
      }
      var mixDays = {};

      // ---- weekly base ----
      function computeBase(presentMap, idealBase) {
        // An override that covers every day someone's in this week decides
        // their base slot for the whole week (an open-ended pinned shift,
        // say) - a shorter one only applies to the specific day(s) it
        // names, via effectiveOverride() in the daily pass below. It's
        // deliberately kept out of the weekly base here, or it would drag
        // every other day that week along with it too.
        var manual = {};
        for (var n6 in byName) {
          var st6 = byName[n6];
          if (st6.role === 'static' || !presentMap[n6].length) continue;
          var ovs = presentMap[n6].map(function (d) { return effectiveOverride(n6, d)[0]; }).filter(Boolean);
          if (ovs.length && ovs.length === presentMap[n6].length) {
            var c6 = {};
            ovs.forEach(function (o) { c6[o] = (c6[o] || 0) + 1; });
            manual[n6] = maxByKey(Object.keys(c6), function (sl) { return [c6[sl], -SLOTS.indexOf(sl)]; });
          }
        }

        var base = {};
        for (var n7 in byName) {
          var st7 = byName[n7];
          if (st7.role === 'fixed' && presentMap[n7].length) base[n7] = manual[n7] || st7.fixed_slot || 'early';
        }
        if (pair.length) {
          var a = pair[0], b = pair[1];
          Object.assign(base, choosePair(a, b, !!presentMap[a].length, !!presentMap[b].length, hist, lastSlot));
          [[a, b], [b, a]].forEach(function (pr) {
            var nm = pr[0], partner = pr[1];
            if (manual[nm] !== undefined && !presentMap[partner].length) base[nm] = manual[nm];
          });
        }
        s.floors.forEach(function (floor) {
          var floorPeople = [];
          for (var nn in byName) if (byName[nn].floor === floor) floorPeople.push(byName[nn]);
          floorPeople.forEach(function (st) {
            if (st.role === 'rotating' && manual[st.name] !== undefined) base[st.name] = manual[st.name];
          });
          var pre = {};
          floorPeople.forEach(function (st) { if (base[st.name] !== undefined) pre[base[st.name]] = (pre[base[st.name]] || 0) + 1; });
          var members = floorPeople
            .filter(function (st) { return st.role === 'rotating' && presentMap[st.name].length && manual[st.name] === undefined; })
            .map(function (st) { return st.name; });

          var minClose = s.min_close[floor];
          if (
            s.fallback_closer && pair.length &&
            byName[s.fallback_closer] && byName[s.fallback_closer].floor === floor &&
            !pair.some(function (p) { return byName[p] && byName[p].floor === floor && base[p] === 'late'; })
          ) {
            minClose = Math.max(0, minClose - 1);
          }
          if (members.length) {
            var takenByRoom = {};
            for (var nb in base) {
              var r = roomOf[nb];
              if (r) { if (!takenByRoom[r]) takenByRoom[r] = new Set(); takenByRoom[r].add(base[nb]); }
            }
            var extTaken = copyTaken(takenByRoom);
            if (idealBase === undefined) {
              if (newRules) {
                Object.assign(base, assignWeeklyBaseV2(members, pre, s.min_open[floor], minClose, win, windowWeeks, lastSlot, rotWi, roomOf, takenByRoom, groupOf));
              } else {
                Object.assign(base, assignWeeklyBase(members, pre, s.min_open[floor], minClose, hist, lastSlot, rotWi, roomOf, takenByRoom, s.weeks));
              }
            } else {
              Object.assign(base, patchWeeklyBase(members, idealBase, pre, s.min_open[floor], minClose, hist, lastSlot, rotWi, roomOf, takenByRoom, s.weeks, !newRules));
            }
            if (newRules && (idealBase === undefined || idealBase === null)) {
              var mine = {};
              members.forEach(function (nm) { if (Object.prototype.hasOwnProperty.call(base, nm)) mine[nm] = base[nm]; });
              fixMidMix(mine, roomOf, groupOf, extTaken);
              Object.assign(base, mine);
            }
          }
        });
        return base;
      }

      // Two different counterfactuals, for two different jobs:
      //
      // baseIfNobodyAway: bounded leave doesn't count as absence, open
      // -ended does (creditedKind) - used only to decide who's "covering
      // because of leave" for the highlight, below. Never feeds the real
      // schedule.
      //
      // fullRotatingBase: the rotating pool at full strength (nobody in
      // it ever absent this week), but fixed hours and the pair's
      // presence are exactly the real week's - used as the patch
      // baseline for the real schedule itself, so opening/closing
      // requirements match the real week exactly and only the rotating
      // pool's own actual absences get patched around.
      var presentCredit = {};
      for (var n5b in byName) presentCredit[n5b] = days.filter(function (d) { return !creditedKind(n5b, d) && !preRot(n5b, d); });
      var baseIfNobodyAway = computeBase(presentCredit);
      var presentFullRotating = {};
      for (var n5d in byName) presentFullRotating[n5d] = byName[n5d].role === 'rotating' ? days.filter(function (d) { return !preRot(n5d, d); }) : present[n5d];
      var fullRotatingBase = computeBase(presentFullRotating);
      var base = computeBase(present, fullRotatingBase);
      var coveringBecauseOfLeave = new Set();
      for (var n5c in base) {
        if (byName[n5c].role === 'rotating' && baseIfNobodyAway[n5c] !== undefined && base[n5c] !== baseIfNobodyAway[n5c]) {
          coveringBecauseOfLeave.add(n5c);
        }
      }

      // fullBase: like fullRotatingBase, but the pair is forced "present"
      // too - a second, deliberately unused-by-the-real-build
      // counterfactual ("if literally nobody was away this week, what
      // would everyone's slot be"), kept only for exports that show a
      // person's intended shift straight through their own holiday/sick
      // week instead of blanking it. Computed separately from
      // fullRotatingBase (which only forces the rotating pool) so
      // widening it here can never change what "patch, don't reshuffle"
      // patches the real schedule against.
      var presentEveryoneRotationDriven = {};
      for (var n5e in byName) {
        var role5e = byName[n5e].role;
        presentEveryoneRotationDriven[n5e] = (role5e === 'rotating' || role5e === 'paired') ? days.filter(function (d) { return !preRot(n5e, d); }) : present[n5e];
      }
      var fullBase = computeBase(presentEveryoneRotationDriven);

      // ---- daily pass ----
      var cells = new Map();
      var ignoredOverride = {};
      days.forEach(function (d) {
        var slotOf = {};
        var overridden = new Set();
        var boundedOverridden = new Set();
        var adjusted = new Set();
        staffKeys.forEach(function (ks) {
          var key = ks[0], st = ks[1];
          if (st.role === 'blank') { cells.set(cellKey(key, d), { kind: 'blank', text: '' }); return; }
          if (st.role === 'vacant') { cells.set(cellKey(key, d), { kind: 'vacant', text: st.hours[weekday(d)] || st.note }); return; }
          var lk = leaveKind(st.name, d);
          if (lk) { cells.set(cellKey(key, d), { kind: 'leave', text: lk }); return; }
          if (preRot(st.name, d)) { cells.set(cellKey(key, d), { kind: 'static', text: st.hours[weekday(d)] || st.note }); return; }
          if (st.role === 'static') {
            var text = overrideText(st.name, d) || st.hours[weekday(d)] || st.note;
            if (isOff(text)) cells.set(cellKey(key, d), { kind: 'leave', text: 'OFF' });
            else cells.set(cellKey(key, d), { kind: 'static', text: text });
            return;
          }
          var eo = effectiveOverride(st.name, d);
          var ov = eo[0], ignored = eo[1];
          if (ignored) (ignoredOverride[st.name] = ignoredOverride[st.name] || []).push(d);
          if (ov) {
            slotOf[st.name] = ov;
            overridden.add(st.name);
            if (boundedOverride(st.name, d)) boundedOverridden.add(st.name);
          } else {
            var softSlot = st.role === 'rotating' && inputs.soft_slots && inputs.soft_slots[st.name] ? inputs.soft_slots[st.name][d] : null;
            slotOf[st.name] = softSlot || base[st.name];
          }
        });

        if (s.closure_days && s.closure_days[d]) return; // closed: no cover, pairing or room rule applies

        // A day with someone away is judged on opening / closing cover only:
        // the age-group mix is not checked (or reported) on it.
        var awayToday = staffKeys.some(function (ks2) {
          var c2 = cells.get(cellKey(ks2[0], d));
          return (ks2[1].role === 'rotating' || ks2[1].role === 'paired') && c2 && c2.kind === 'leave' &&
            c2.text !== 'Bank Holiday' && c2.text !== 'OFF' && c2.text !== 'Maternity Leave';
        });
        var fb = s.fallback_closer;
        var fbAssignment = fb ? cells.get(cellKey(fb, d)) : null;
        // The fallback closer covers whenever they're actually working that day
        // (not on leave/OFF) - their own typed hours don't gate it, since
        // covering closing IS them working later than usual, not a condition
        // they either happen to meet or don't. Their displayed hours are
        // extended below (unless overridden) to say so.
        var fbAvailable = !!(fb && byName[fb] && fbAssignment && fbAssignment.kind === 'static');

        // Half days: the person is at work, but a morning off means they are not
        // there for the opening and an afternoon off means they are not there for
        // the closing. For the cover counts only, such a person is treated as on a
        // middle shift and cannot be moved.
        var partToday = {};
        (inputs.part_leave || []).forEach(function (lv) {
          if (lv.start <= d && (lv.end == null || d <= lv.end) && Object.prototype.hasOwnProperty.call(slotOf, lv.name)) partToday[lv.name] = [lv.part, lv.kind];
        });
        var realSlot = {}, frozen = new Set(overridden);
        Object.keys(partToday).forEach(function (n) {
          var pt = partToday[n][0];
          if (pt === 'am' && slotOf[n] === 'early') { realSlot[n] = 'early'; slotOf[n] = 'mid1'; frozen.add(n); }
          else if (pt === 'pm' && slotOf[n] === 'late') { realSlot[n] = 'late'; slotOf[n] = 'mid2'; frozen.add(n); }
        });

        s.floors.forEach(function (floor) {
          var need = needs(floor, s);
          var fallbackCovering = false;
          if (fbAvailable && pair.length && byName[fb].floor === floor && (need.late || 0) > 0) {
            var covered = pair.some(function (p) { return byName[p] && byName[p].floor === floor && slotOf[p] === 'late'; });
            if (!covered) {
              need = Object.assign({}, need);
              need.late = Math.max(0, need.late - 1);
              fallbackCovering = true;
              checks.push({
                level: 'INFO', rule: 'Closing fallback',
                message: fb + ' covers closing on ' + fmtDay(d) + ' because neither ' + pair[0] + ' nor ' + pair[1] + ' is closing.',
                day: d, week: wi,
              });
              // Their displayed hours stay exactly as typed - covering closing
              // doesn't rewrite the roster sheet on their behalf. If the
              // manager wants their hours to actually show as later that day,
              // that's a manual override she types in herself.
            }
          }
          repairFloor(d, floor, slotOf, frozen, byName, s, costFn, checks, wi, need, roomOf, adjusted, newRules, coverCount, recentCover, inputs.lookahead);
          if (fallbackCovering) capLateForFallback(d, floor, slotOf, frozen, byName, s, need, costFn, checks, wi, fb, roomOf, adjusted);
          checkFloor(d, floor, slotOf, byName, s, checks, wi, need);
          if (newRules && !awayToday) {
            ['mid1', 'mid2'].forEach(function (mid) {
              var group = Object.keys(slotOf).filter(function (nm) { return slotOf[nm] === mid && byName[nm].floor === floor; });
              var kinds = {};
              group.forEach(function (nm) { kinds[groupOf[nm] || ''] = true; });
              if (group.length >= 2) {
                [['Y', 'younger-room'], ['O', 'older-room']].forEach(function (kl) {
                  if (!kinds[kl[0]]) { var mk = mid + '|' + kl[1]; (mixDays[mk] = mixDays[mk] || []).push(d); }
                });
              }
            });
          }
        });

        // A half-day person is left out of the same-room check that day (they are not
        // there for that start).
        var slotsForRooms = {};
        Object.keys(slotOf).forEach(function (n) { if (!Object.prototype.hasOwnProperty.call(realSlot, n)) slotsForRooms[n] = slotOf[n]; });
        checkRooms(d, slotsForRooms, roomOf, s.shifts, checks, wi);
        Object.keys(realSlot).forEach(function (n) { slotOf[n] = realSlot[n]; });

        // rotating colleagues away today whose own slot is the one being covered
        // (all of them if none can be matched)
        var awayToday = function (slotWanted) {
          var away = [];
          for (var oo in byName) {
            var so = byName[oo], oc = cells.get(cellKey(oo, d));
            if (so.role === 'rotating' && oc && oc.kind === 'leave' && oc.text !== 'Bank Holiday' && oc.text !== 'OFF' &&
                oc.text !== 'Maternity Leave' && (oc.text || '').indexOf('Closed') !== 0) away.push(oo);
          }
          var same = away.filter(function (o) { return (base[o] || ((inputs.lookahead && inputs.lookahead[o]) || {})[d]) === slotWanted; });
          var partGap = Object.keys(realSlot).filter(function (o) { return realSlot[o] === slotWanted; }); // half day: not there for this opening / closing
          return same.length ? same : partGap.length ? partGap : away;
        };
        for (var name in slotOf) {
          var slot = slotOf[name];
          var wasAdjusted = adjusted.has(name) || coveringBecauseOfLeave.has(name) || boundedOverridden.has(name);
          var noteCover = [];
          if (adjusted.has(name)) noteCover = awayToday(slot);
          else if (inputs.lookahead && inputs.lookahead[name] && inputs.lookahead[name][d] === slot && inputs.cover_notes && inputs.cover_notes[name] && inputs.cover_notes[name][d]) noteCover = inputs.cover_notes[name][d].slice();
          var cellText = shiftLabel(s.shifts[slot]), partLabel = '';
          if (Object.prototype.hasOwnProperty.call(partToday, name)) {
            var psh = s.shifts[slot];
            if (partToday[name][0] === 'am') { cellText = t12((psh.start + 300) % 1440) + ' – ' + t12(psh.end); partLabel = partToday[name][1] + ' – morning off'; }
            else { cellText = t12(psh.start) + ' – ' + t12((psh.start + 240) % 1440); partLabel = partToday[name][1] + ' – afternoon off'; }
          }
          cells.set(cellKey(name, d), { kind: 'shift', slot: slot, text: cellText, part_label: partLabel, overridden: overridden.has(name), adjusted: wasAdjusted, saved_cover: noteCover });
        }
      });

      if (pair.length) reportPairing(pair, days, cells, leaveKind, ignoredOverride, checks, wi, s.closure_days);

      weeks.push({ monday: monday, days: days, cells: cells, full_base: fullBase });

      Object.keys(mixDays).forEach(function (mk) {
        var parts = mk.split('|'), mdays = mixDays[mk];
        checks.push({
          level: 'WARNING', rule: 'Age-group mix',
          message: 'The ' + t12(s.shifts[parts[0]].start) + ' group has no ' + parts[1] + ' staff on ' + fmtDays(mdays) + '.',
          day: mdays[0], week: wi,
        });
      });
      if (!fullyClosed) {
        for (var nwk in win) {
          var rr = roomOf[nwk], held = {};
          if (rr) {
            for (var oo in byName) {
              if (Object.prototype.hasOwnProperty.call(base, oo) && byName[oo].role !== 'rotating' && roomOf[oo] === rr) held[base[oo]] = true;
            }
          }
          win[nwk].push([Object.prototype.hasOwnProperty.call(base, nwk) ? base[nwk] : null, !!held.early, !!held.late]);
        }

        for (var n8 in byName) {
          var slots = days.map(function (d) { return cells.get(cellKey(n8, d)); })
            .filter(function (c) { return c && c.kind === 'shift'; })
            .map(function (c) { return c.slot; });
          slots.forEach(function (sl) { period[n8][sl] = (period[n8][sl] || 0) + 1; });
          if (slots.length) lastSlot[n8] = mostCommonSlot(slots);
          // hist (which decides *future* weeks' base-slot ordering) is
          // credited for the week's whole base slot, not just the days
          // actually worked - so a mid-week leave changes only that
          // person's own cells (and, when cover genuinely needs it, someone
          // else's matching day via the daily repair pass) instead of
          // quietly shifting everyone else's rotation in later weeks just
          // because the absent person's own count came out lower than a
          // full week would have given them. period (the Fairness screen)
          // stays truthful to days actually worked.
          if (Object.prototype.hasOwnProperty.call(base, n8)) {
            var creditSlot = base[n8];
            hist[n8][creditSlot] = (hist[n8][creditSlot] || 0) + NDAYS;
            lastSlot[n8] = creditSlot;
          } else {
            slots.forEach(function (sl) { hist[n8][sl] = (hist[n8][sl] || 0) + 1; });
          }
        }
        rotWi++;
      }

    }

    balanceProtectedSlots(weeks, byName, roomOf, period, hist, lastSlot, inputs.last_slot, nOldWeeks);

    return {
      // Output order only: rows may be moved for display without touching the
      // order the planner used.
      inputs: inputs, staff_keys: staffKeys.map(function (ks, i) { return [i, ks]; })
        .sort(function (a, b) {
          var da = a[1][1].display_order, db = b[1][1].display_order;
          da = (da === null || da === undefined) ? a[0] : da; db = (db === null || db === undefined) ? b[0] : db;
          return da !== db ? da - db : a[0] - b[0];
        }).map(function (p) { return p[1]; }),
      weeks: weeks, checks: checks,
      period_counts: period, cumulative_counts: hist, last_slot: lastSlot,
    };
  }

  // ---------------------------------------------------------------- duties.js port
  var DUTY_SLOTS = [
    'Hallway upstairs / Hoover stairs upstairs',
    "Children's Toilets",
    'Staff Toilet upstairs',
    'Kitchen',
    'Staff Room',
    'Hallway downstairs / windows / door handles',
    'Staff Toilet',
    'Bins',
    'Back Garden',
    'Front creche',
    'Paper & Soap dispensers',
  ];
  // Staff Room, Front creche and Paper & Soap dispensers also accept
  // 'early' - the real printed roster (two weeks running) shows them going
  // to whoever finishes at 16:30 too, not just 17:00 (Jason, always
  // 7:30-4:30, rotates through Front creche and Paper & Soap dispensers;
  // Staff Room went to an early finisher both weeks). Hallway downstairs
  // also accepts 'mid1' for the same reason.
  var DUTY_ELIGIBLE_SLOTS = {
    'Kitchen': new Set(['mid2', 'late']),
    'Hallway downstairs / windows / door handles': new Set(['mid1', 'mid2', 'late']),
    "Children's Toilets": new Set(['mid2', 'late']),
    'Bins': new Set(['early']),
    'Back Garden': new Set(['mid1', 'mid2']),
    'Staff Toilet upstairs': new Set(['early']),
    'Staff Toilet': new Set(['early']),
    'Hallway upstairs / Hoover stairs upstairs': new Set(['mid1']),
    'Staff Room': new Set(['early', 'mid1']),
    'Front creche': new Set(['early', 'mid1']),
    'Paper & Soap dispensers': new Set(['early', 'mid1']),
  };
  var DUTY_MIN_SLOT = {};
  Object.keys(DUTY_ELIGIBLE_SLOTS).forEach(function (duty) {
    var best = null;
    DUTY_ELIGIBLE_SLOTS[duty].forEach(function (sl) {
      if (best === null || SLOTS.indexOf(sl) < SLOTS.indexOf(best)) best = sl;
    });
    DUTY_MIN_SLOT[duty] = best;
  });
  // Bins and Back Garden go ONLY to their listed shifts (Bins: the 7:30
  // starters; Back Garden: the 17:00 / 17:30 finishers) - left blank rather
  // than given to another shift. LEGACY_DUTY marks weeks saved before the
  // split: they are re-planned instead of pinned.
  var STRICT_DUTIES = { 'Bins': true, 'Back Garden': true };
  var LEGACY_DUTY = 'Back Garden & Bins';
  var CONTEXT_ROWS = ['Cot Room', 'Changing Area'];
  var FIXED_DUTIES = [['Dusting', ['Sue']], ['Laundry', ['Shehnaz', 'Priscilla']]];
  var EXTRA_POOL = ['Jason'];

  function dutyPool(inputs) {
    var fixedNames = new Set();
    FIXED_DUTIES.forEach(function (fd) { fd[1].forEach(function (n) { fixedNames.add(n); }); });
    var pool = [];
    inputs.staff.forEach(function (st) {
      if (st.role === 'rotating' && st.name && !fixedNames.has(st.name)) pool.push(st.name);
    });
    EXTRA_POOL.forEach(function (n) {
      if (pool.indexOf(n) === -1 && inputs.staff.some(function (st) { return st.name === n; })) pool.push(n);
    });
    return pool;
  }
  // True if `name` is rostered for more than half of `days` - present
  // enough of the week to meaningfully take a duty for it. A single day
  // away shouldn't drop someone out of the whole week's duty rotation -
  // only being away most or all of the week should.
  function presentMostOfWeek(inputs, name, days) {
    var st = inputs.staff.filter(function (s) { return s.name === name; })[0];
    if (!st) return false;
    var presentDays = 0;
    for (var i = 0; i < days.length; i++) {
      var d = days[i];
      if (st.start_date && d < st.start_date) continue;
      if (st.end_date && d > st.end_date) continue;
      if (inputs.leave.some(function (lv) { return lv.name === name && lv.start <= d && (lv.end == null || d <= lv.end); })) continue;
      presentDays++;
    }
    return presentDays * 2 > days.length;
  }
  function weeklySlot(roster, weekIndex, name) {
    var week = roster.weeks[weekIndex];
    var slots = [];
    week.days.forEach(function (d) {
      var c = week.cells.get(cellKey(name, d));
      if (c && c.kind === 'shift') slots.push(c.slot);
    });
    if (!slots.length) return null;
    var counts = {};
    slots.forEach(function (sl) { counts[sl] = (counts[sl] || 0) + 1; });
    return maxByKey(Object.keys(counts), function (sl) { return [counts[sl], -SLOTS.indexOf(sl)]; });
  }

  // Port of duties.py's REPEAT_GAP_WEEKS/BLANK_FIRST/cost weights - see
  // the Python for the rationale. Integer costs (all well under 2^53) and
  // the same scan order as _min_cost_assignment(), so both engines pick
  // the identical rota.
  var REPEAT_GAP_WEEKS = 6;
  var BLANK_FIRST = ['Paper & Soap dispensers', 'Front creche'];
  var D_FORBID = 1e12, D_BLANK = 1e9, D_BLANK_IMPORTANT = 1e7, D_MOVED = 1e6, D_NOT_IDEAL = 1e5;
  // More people than duties: one late-finish duty a week is shared by two people.
  var SHARED_CANDIDATES = ['Kitchen', "Children's Toilets", 'Hallway downstairs / windows / door handles'];
  var D_SHARE_BLANK = 5e8;
  var D_PER_TIME_DONE = 1e3, D_PER_WEEK_RECENT = 10, D_RECENCY_CAP = DUTY_SLOTS.length;

  function minCostAssignment(cost) {
    var n = cost.length;
    if (!n) return [];
    var m = cost[0].length;
    var u = [], v = [], p = [], way = [], j;
    for (j = 0; j <= n; j++) u.push(0);
    for (j = 0; j <= m; j++) { v.push(0); p.push(0); way.push(0); }
    for (var i = 1; i <= n; i++) {
      p[0] = i;
      var j0 = 0;
      var minv = [], used = [];
      for (j = 0; j <= m; j++) { minv.push(null); used.push(false); }
      while (true) {
        used[j0] = true;
        var i0 = p[j0], delta = null, j1 = 0;
        for (j = 1; j <= m; j++) {
          if (used[j]) continue;
          var cur = cost[i0 - 1][j - 1] - u[i0] - v[j];
          if (minv[j] === null || cur < minv[j]) { minv[j] = cur; way[j] = j0; }
          if (delta === null || minv[j] < delta) { delta = minv[j]; j1 = j; }
        }
        for (j = 0; j <= m; j++) {
          if (used[j]) { u[p[j]] += delta; v[j] -= delta; } else { minv[j] -= delta; }
        }
        j0 = j1;
        if (p[j0] === 0) break;
      }
      while (true) {
        var jw = way[j0];
        p[j0] = p[jw];
        j0 = jw;
        if (j0 === 0) break;
      }
    }
    var result = [];
    for (j = 0; j < n; j++) result.push(-1);
    for (j = 1; j <= m; j++) if (p[j]) result[p[j] - 1] = j - 1;
    return result;
  }

  function dutyWeekIndex(inputs, mondayIso) {
    return Math.floor((toEpochDay(mondayIso) - toEpochDay(inputs.settings.roster_start)) / 7);
  }

  function buildDutyRoster(inputs, roster, priorWeeks, pinnedWeeks, keepWeeks) {
    var pool = dutyPool(inputs);
    priorWeeks = priorWeeks || {};
    pinnedWeeks = pinnedWeeks || {};
    keepWeeks = keepWeeks || {};
    var timesDone = {}, lastDone = {};
    function has(obj, k) { return Object.prototype.hasOwnProperty.call(obj, k); }
    function remember(name, duty, wi) {
      if (!has(timesDone, name)) timesDone[name] = {};
      timesDone[name][duty] = (timesDone[name][duty] || 0) + 1;
      if (!has(lastDone, name)) lastDone[name] = {};
      if (!has(lastDone[name], duty) || wi > lastDone[name][duty]) lastDone[name][duty] = wi;
    }
    Object.keys(priorWeeks).sort().forEach(function (mondayIso) {
      var wi = dutyWeekIndex(inputs, mondayIso);
      if (wi >= 0) return;
      var week = priorWeeks[mondayIso] || {};
      Object.keys(week).forEach(function (duty) {
        if (DUTY_SLOTS.indexOf(duty) === -1) return;
        (week[duty] || []).forEach(function (n) { remember(n, duty, wi); });
      });
    });
    function weeksSince(name, duty, wi) {
      return (has(lastDone, name) && has(lastDone[name], duty)) ? wi - lastDone[name][duty] : null;
    }

    var weeksOut = [];
    // `eff` counts the weeks the creche was open: a week closed on every day
    // does not use up anyone's turn, so the no-repeat gaps and the tie-break
    // order carry on from the last open week when it reopens.
    var eff = 0;
    for (var wi = 0; wi < inputs.settings.weeks; wi++) {
      var monday = addDays(inputs.settings.roster_start, wi * 7);
      var days = [];
      for (var i = 0; i < NDAYS; i++) days.push(addDays(monday, i));
      var closures = inputs.settings.closure_days || {};
      if (days.every(function (d) { return closures[d]; })) {
        var closedRows = CONTEXT_ROWS.concat(DUTY_SLOTS).concat(FIXED_DUTIES.map(function (fd) { return fd[0]; }))
          .map(function (duty) { return { duty: duty, people: [] }; });
        weeksOut.push({ monday: monday, assignments: closedRows, unfilled: [], repeat_picks: [] });
        continue;
      }
      var assignedByDuty = {};
      var repeatPicks = [];

      var pinned = has(pinnedWeeks, monday) ? pinnedWeeks[monday] : null;
      if (pinned && Object.keys(pinned).length) {
        DUTY_SLOTS.forEach(function (duty) {
          if (pinned[duty] && pinned[duty].length) assignedByDuty[duty] = pinned[duty].slice();
        });
        (inputs.duty_overrides || []).forEach(function (ov) {
          var a = assignedByDuty[ov.duty];
          if (ov.week !== monday || !a || a.length !== 1 || a[0] !== ov.name) return;
          var gap = weeksSince(ov.name, ov.duty, eff);
          if (gap !== null && gap < REPEAT_GAP_WEEKS) repeatPicks.push({ duty: ov.duty, name: ov.name, weeks_ago: gap });
        });
      } else {
        var remaining = pool.filter(function (n) { return presentMostOfWeek(inputs, n, days); });
        var slotOf = {};
        remaining.forEach(function (n) { slotOf[n] = weeklySlot(roster, wi, n); });

        (inputs.duty_overrides || []).forEach(function (ov) {
          if (ov.week !== monday || DUTY_SLOTS.indexOf(ov.duty) === -1) return;
          if (assignedByDuty[ov.duty] || remaining.indexOf(ov.name) === -1) return;
          var ovSlot = slotOf[ov.name];
          if (!ovSlot || SLOTS.indexOf(ovSlot) < SLOTS.indexOf(DUTY_MIN_SLOT[ov.duty])) return;
          if (STRICT_DUTIES[ov.duty] && !DUTY_ELIGIBLE_SLOTS[ov.duty].has(ovSlot)) return;
          var gap = weeksSince(ov.name, ov.duty, eff);
          if (gap !== null && gap < REPEAT_GAP_WEEKS) repeatPicks.push({ duty: ov.duty, name: ov.name, weeks_ago: gap });
          remaining = remaining.filter(function (x) { return x !== ov.name; });
          assignedByDuty[ov.duty] = [ov.name];
        });

        var openDuties = DUTY_SLOTS.filter(function (d) { return !assignedByDuty[d]; });
        var offset = pool.length ? eff % pool.length : 0;
        var tieOrder = pool.slice(offset).concat(pool.slice(0, offset));
        var people = tieOrder.filter(function (n) { return remaining.indexOf(n) !== -1 && slotOf[n]; });
        var keep = (has(keepWeeks, monday) && keepWeeks[monday]) || {};
        var hasKeep = Object.keys(keep).length > 0;
        var rows = openDuties.map(function (d) { return [d, false]; });
        var ordinal = toEpochDay(monday) + 719163;
        var sharedDuty = SHARED_CANDIDATES[Math.floor(ordinal / 7) % SHARED_CANDIDATES.length];
        if (people.length > openDuties.length) rows.push([sharedDuty, true]);
        var cost = rows.map(function (rowDef, r) {
          var duty = rowDef[0], isExtra = rowDef[1];
          var row = [];
          var minIndex = SLOTS.indexOf(DUTY_MIN_SLOT[duty]);
          var keptList = keep[duty] || [];
          people.forEach(function (n, k) {
            var gap = weeksSince(n, duty, eff);
            var kept = isExtra ? (keptList.length > 1 && keptList[1] === n) : (keptList.length > 0 && keptList[0] === n);
            if (SLOTS.indexOf(slotOf[n]) < minIndex || (STRICT_DUTIES[duty] && !DUTY_ELIGIBLE_SLOTS[duty].has(slotOf[n])) || (gap !== null && gap < REPEAT_GAP_WEEKS && !kept)) { row.push(D_FORBID); return; }
            var c = DUTY_ELIGIBLE_SLOTS[duty].has(slotOf[n]) ? 0 : D_NOT_IDEAL;
            if (hasKeep && !kept) c += D_MOVED;
            c += ((timesDone[n] && timesDone[n][duty]) || 0) * D_PER_TIME_DONE;
            c += (D_RECENCY_CAP - Math.min(gap !== null ? gap : D_RECENCY_CAP, D_RECENCY_CAP)) * D_PER_WEEK_RECENT;
            c += k;
            row.push(c);
          });
          rows.forEach(function (rd, b) {
            if (b !== r) { row.push(D_FORBID); return; }
            if (isExtra) { row.push(D_SHARE_BLANK); return; }
            var cb = D_BLANK + (BLANK_FIRST.indexOf(duty) !== -1 ? BLANK_FIRST.indexOf(duty) : D_BLANK_IMPORTANT);
            if (keep[duty] && keep[duty].length) cb += D_MOVED;
            row.push(cb);
          });
          return row;
        });
        minCostAssignment(cost).forEach(function (col, r) {
          if (col >= 0 && col < people.length && cost[r][col] < D_FORBID) {
            if (rows[r][1]) assignedByDuty[rows[r][0]] = (assignedByDuty[rows[r][0]] || []).concat([people[col]]);
            else assignedByDuty[rows[r][0]] = [people[col]];
          }
        });
      }

      DUTY_SLOTS.forEach(function (duty) {
        (assignedByDuty[duty] || []).forEach(function (n) { remember(n, duty, eff); });
      });
      var unfilled = DUTY_SLOTS.filter(function (duty) { return !assignedByDuty[duty]; });

      var assignments = CONTEXT_ROWS.map(function (duty) { return { duty: duty, people: [] }; });
      DUTY_SLOTS.forEach(function (duty) {
        assignments.push({ duty: duty, people: assignedByDuty[duty] || [] });
      });
      FIXED_DUTIES.forEach(function (fd) {
        var duty = fd[0], names = fd[1];
        var present = names.filter(function (n) { return presentMostOfWeek(inputs, n, days); });
        assignments.push({ duty: duty, people: present.length ? present : names });
      });
      weeksOut.push({ monday: monday, assignments: assignments, unfilled: unfilled, repeat_picks: repeatPicks });
      eff++;
    }
    return weeksOut;
  }

  // ---------------------------------------------------------------- protected (locked) duty weeks
  // Port of duties.py's extract_locked_duties()/build_protected_duty_roster()
  // - the duty-rota equivalent of engine.js's own buildProtectedRoster(),
  // so a later, unrelated change doesn't reshuffle who's on which duty
  // in a week already shared with staff. No correction-and-reconverge
  // loop needed here (unlike the shift side): duty eligibility depends
  // only on who's present (leave) and their weekly shift slot, both
  // already frozen for any week the shift roster's own protection left
  // untouched, so a locked duty assignment for an untouched week is
  // still valid and can simply be substituted in.
  function extractLockedDuties(dutyWeeks) {
    var out = {};
    dutyWeeks.forEach(function (dw) {
      var week = {};
      dw.assignments.forEach(function (a) {
        if (DUTY_SLOTS.indexOf(a.duty) !== -1) week[a.duty] = a.people;
      });
      out[dw.monday] = week;
    });
    return out;
  }

  function buildProtectedDutyRoster(inputs, roster, lockedDuties, touchedRanges, priorWeeks) {
    function weekIsTouched(monday) {
      var days = [];
      for (var i = 0; i < NDAYS; i++) days.push(addDays(monday, i));
      return touchedRanges.some(function (r) { return days.some(function (d) { return r[0] <= d && d <= r[1]; }); });
    }
    var pinned = {}, keep = {};
    for (var wi = 0; wi < inputs.settings.weeks; wi++) {
      var monday = addDays(inputs.settings.roster_start, wi * 7);
      var lockedWeek = lockedDuties[monday];
      if (lockedWeek && Object.keys(lockedWeek).length) ((lockedWeek[LEGACY_DUTY] || weekIsTouched(monday)) ? keep : pinned)[monday] = lockedWeek;
    }
    return buildDutyRoster(inputs, roster, priorWeeks, pinned, keep);
  }

  function dutyFairness(inputs, weeks) {
    var totals = {};
    dutyPool(inputs).forEach(function (n) { totals[n] = 0; });
    weeks.forEach(function (week) {
      week.assignments.forEach(function (a) {
        a.people.forEach(function (p) { if (p in totals) totals[p]++; });
      });
    });
    return totals;
  }

  // ---------------------------------------------------------------- db_import.js port
  function staffFromDoc(doc) {
    var role = doc.role || 'blank';
    var fixedSlot = null;
    if (role === 'fixed') {
      var note = doc.note || '';
      fixedSlot = SLOTS.indexOf(note) !== -1 ? note : 'early';
    }
    var hours = doc.hours || ['', '', '', '', ''];
    return {
      name: doc.name || '', floor: doc.floor || 'All', role: role, note: doc.note || '',
      fixed_slot: fixedSlot, hours: hours.slice(), number: doc.number || '',
      start_date: doc.startDate || null, end_date: doc.endDate || null, room: doc.room || '',
      rotate_from: doc.rotateFrom || null,
      display_order: (doc.displayOrder === undefined || doc.displayOrder === null) ? null : doc.displayOrder,
      room_from: doc.roomFrom || null, prev_room: doc.prevRoom || '',
    };
  }
  function leaveFromDoc(doc) { return { name: doc.name, start: doc.start, end: doc.end || null, kind: doc.kind || 'Leave', part: doc.part || '' }; }
  function overrideFromTransferDoc(doc) {
    var note = doc.swap && doc.swapWith ? 'swapped with ' + doc.swapWith : doc.manual ? 'adjusted' : '';
    return { name: doc.name, start: doc.start, end: doc.end || null, slot: doc.slot || null, text: doc.text || '', note: note };
  }
  function dutyOverrideFromDoc(doc) { return { name: doc.name, week: doc.week, duty: doc.duty }; }
  function seedNewJoinerHistory(staff, history) {
    var scheduled = new Set(['rotating', 'fixed', 'paired']);
    var countedNames = staff.filter(function (s) { return scheduled.has(s.role) && s.name && (s.name in history); }).map(function (s) { return s.name; });
    var avg;
    if (countedNames.length) {
      avg = {};
      SLOTS.forEach(function (slot) {
        avg[slot] = pyRound(countedNames.reduce(function (sum, n) { return sum + g(history[n], slot); }, 0) / countedNames.length);
      });
    } else {
      avg = {}; SLOTS.forEach(function (slot) { avg[slot] = 0; });
    }
    var seeded = Object.assign({}, history);
    staff.forEach(function (st) {
      if (scheduled.has(st.role) && st.name && !(st.name in seeded)) seeded[st.name] = Object.assign({}, avg);
    });
    return seeded;
  }
  function buildInputsFromDb(settings, staffDocs, leaveDocs, transferDocs, history, lastSlot, dutyOverrideDocs, priorSlots) {
    var ordered = staffDocs.slice().sort(function (a, b) { return (a.order || 0) - (b.order || 0); });
    var staff = ordered.map(staffFromDoc);
    var allLeave = leaveDocs.map(leaveFromDoc);
    var leave = allLeave.filter(function (lv) { return !lv.part; });
    var partLeave = allLeave.filter(function (lv) { return !!lv.part; }); // half days: the person is still at work
    history = seedNewJoinerHistory(staff, history);
    var overrides = transferDocs.filter(function (d) { return d.slot || d.text; }).map(overrideFromTransferDoc);
    var dutyOverrides = (dutyOverrideDocs || []).map(dutyOverrideFromDoc);
    return {
      settings: settings, staff: staff, leave: leave, part_leave: partLeave, overrides: overrides,
      duty_overrides: dutyOverrides, history: history, last_slot: lastSlot, prior_slots: priorSlots || {},
    };
  }

  // ---------------------------------------------------------------- build_preview.js port
  var ADJUSTMENT_RULES = new Set(['Cover adjusted', 'Closing fallback']);

  function summaryJson(inputs, roster) {
    var weeksOut = [];
    roster.weeks.forEach(function (week, wi) {
      var breaches = roster.checks.filter(function (c) { return c.week === wi && c.level === 'BREACH'; }).map(function (c) { return c.message; });
      var warnings = roster.checks.filter(function (c) { return c.week === wi && c.level === 'WARNING'; }).map(function (c) { return c.message; });
      var adjustments = roster.checks.filter(function (c) { return c.week === wi && ADJUSTMENT_RULES.has(c.rule); }).map(function (c) { return c.message; });
      var infos = roster.checks.filter(function (c) { return c.week === wi && c.level === 'INFO' && !ADJUSTMENT_RULES.has(c.rule); }).map(function (c) { return c.message; });
      var working = [], people = [];
      roster.staff_keys.forEach(function (ks) {
        var key = ks[0], st = ks[1];
        if (st.role === 'blank') return;
        var label = st.name || (st.role === 'vacant' ? 'Vacant post' : '');
        if (!label) return;
        var daysOut = week.days.map(function (d) {
          var c = week.cells.get(cellKey(key, d));
          return { text: c.text || '', kind: c.kind, adjusted: !!c.adjusted, cover_for: c.cover_for || [], note: c.note || '', part: c.part_label || '' };
        });
        people.push({ name: label, role: st.role, days: daysOut });
        if (st.role !== 'vacant' && week.days.some(function (d) {
          var c = week.cells.get(cellKey(key, d)); return c && (c.kind === 'shift' || c.kind === 'static');
        })) working.push(st.name);
      });
      weeksOut.push({
        label: weekLabel(week.days), monday: week.monday, day_names: DAY_NAMES,
        breaches: breaches, warnings: warnings, adjustments: adjustments, notes: infos,
        working: working, people: people,
      });
    });
    return { title: inputs.settings.title, weeks: weeksOut };
  }

  function dutiesJson(inputs, dutyWeeks) {
    return dutyWeeks.map(function (dw) {
      var days = []; for (var i = 0; i < NDAYS; i++) days.push(addDays(dw.monday, i));
      return { label: weekLabel(days), monday: dw.monday, assignments: dw.assignments, unfilled: dw.unfilled, repeat_picks: dw.repeat_picks || [] };
    });
  }

  function fairnessJson(inputs, roster, dutyWeeks) {
    var rotatingNames = inputs.staff.filter(function (st) { return st.role === 'rotating' && st.name; }).map(function (st) { return st.name; });
    var shiftRows = rotatingNames.map(function (name) {
      var pc = roster.period_counts[name] || {};
      return { name: name, early: g(pc, 'early'), mid1: g(pc, 'mid1'), mid2: g(pc, 'mid2'), late: g(pc, 'late') };
    });
    var totals = dutyFairness(inputs, dutyWeeks);
    var dutyRows = dutyPool(inputs).map(function (name) { return { name: name, duties: totals[name] || 0 }; });
    return { shifts: shiftRows, duties: dutyRows };
  }

  // ---------------------------------------------------------------- protected (locked) weeks
  // Port of engine.py's extract_locked_slots/build_protected_roster - keeps
  // an already-shared roster from rippling when an unrelated later change
  // comes in. See the Python docstrings for the full rationale; kept a
  // faithful translation here, including the fixed-point correction loop
  // (pinning one locked day can itself nudge the rotation on some OTHER
  // day in the same rebuild, so one pass isn't always enough to converge).
  function extractLockedSlots(roster, days) {
    var daySet = days ? new Set(days) : null;
    var out = {};
    roster.weeks.forEach(function (week) {
      week.days.forEach(function (d) {
        if (daySet && !daySet.has(d)) return;
        roster.staff_keys.forEach(function (ks) {
          var st = ks[1];
          if ((st.role !== 'rotating' && st.role !== 'paired') || !st.name) return;
          var cell = week.cells.get(cellKey(st.name, d));
          if (cell && cell.kind === 'shift') {
            if (!out[st.name]) out[st.name] = {};
            out[st.name][d] = cell.slot;
          }
        });
      });
    });
    return out;
  }

  function extractCoverNotes(roster, days) {
    var daySet = days ? new Set(days) : null;
    var out = {};
    roster.weeks.forEach(function (week) {
      week.days.forEach(function (d) {
        if (daySet && !daySet.has(d)) return;
        roster.staff_keys.forEach(function (ks) {
          var st = ks[1];
          if ((st.role !== 'rotating' && st.role !== 'paired') || !st.name) return;
          var cell = week.cells.get(cellKey(st.name, d));
          if (cell && cell.kind === 'shift' && cell.saved_cover && cell.saved_cover.length) {
            if (!out[st.name]) out[st.name] = {};
            out[st.name][d] = cell.saved_cover.slice();
          }
        });
      });
    });
    return out;
  }

  function buildProtectedRoster(inputs, lockedRoster, touchedRanges, highlightRanges, freeNames, freeRanges, softRanges, lockedCovers) {
    function isTouched(d) {
      return touchedRanges.some(function (r) { return r[0] <= d && d <= r[1]; });
    }
    function findCorrections(roster) {
      var corrections = [];
      roster.weeks.forEach(function (week) {
        week.days.forEach(function (d) {
          if (isTouched(d)) return;
          roster.staff_keys.forEach(function (ks) {
            var st = ks[1];
            if ((st.role !== 'rotating' && st.role !== 'paired') || !st.name) return;
            // Open for this person only (just added / just changed room): planned
            // freely while everyone else stays on their saved shift.
            if (freeNames && freeNames[st.name] && (freeRanges || []).some(function (r) { return r[0] <= d && d <= r[1]; })) return;
            var lockedSlot = (lockedRoster[st.name] || {})[d];
            if (lockedSlot == null) return;
            var cell = week.cells.get(cellKey(st.name, d));
            if (cell && cell.kind === 'shift' && cell.slot !== lockedSlot) {
              corrections.push({ name: st.name, start: d, end: d, slot: lockedSlot, text: '' });
            }
          });
        });
      });
      return corrections;
    }

    // A cell's `adjusted` highlight flags "different from the normal
    // rotation" against a fixed counterfactual (as if the leave/override
    // never happened), which never expires on its own - every cell a
    // leave ever touched would stay highlighted on every future rebuild,
    // not just the day it was new. A day outside touchedRanges is, by
    // definition, already-shared old news (that's the point of locking
    // it), so its highlight should have expired along with its right to
    // rebalance.
    // `highlightRanges` (days a real leave/override change covers) decides
    // what keeps its highlight; `touchedRanges` only decides what's free
    // to recompute - they differ after a staff edit, which reopens later
    // weeks without anyone having been moved to cover anything.
    var keepRanges = highlightRanges || touchedRanges;
    function clearStaleAdjusted(roster) {
      roster.weeks.forEach(function (week) {
        week.days.forEach(function (d) {
          if (keepRanges.some(function (r) { return r[0] <= d && d <= r[1]; })) return;
          roster.staff_keys.forEach(function (ks) {
            var cell = week.cells.get(cellKey(ks[0], d));
            if (cell && cell.adjusted) cell.adjusted = false;
          });
        });
      });
    }

    // A cell is highlighted only when its shift differs from the version
    // already saved (the lock) - a genuine change to what was shared. The
    // engine's own `adjusted` flag compares against a no-leave counterfactual
    // instead, which is not what anyone saw, so it is replaced here. A day
    // with no saved version is never highlighted.
    function markChanges(roster) {
      roster.weeks.forEach(function (week) {
        week.days.forEach(function (d) {
          roster.staff_keys.forEach(function (ks) {
            var st = ks[1];
            if ((st.role !== 'rotating' && st.role !== 'paired') || !st.name) return;
            var cell = week.cells.get(cellKey(ks[0], d));
            if (!cell || cell.kind !== 'shift') return;
            var locked = (lockedRoster[st.name] || {})[d];
            cell.adjusted = locked !== undefined && locked !== null && locked !== cell.slot;
          });
        });
      });
    }

    // Also highlight a day where someone works a different shift from the
    // rest of their own week while a colleague is away - they are covering.
    // The colleague must have been working that week (a part-week absence)
    // or the week before (a leave that has just begun), so a long-running
    // leave does not colour everyone for months.
    function markCover(roster) {
      roster.weeks.forEach(function (week) {
        week.cells.forEach(function (cell) {
          if (cell.kind === 'shift' && cell.saved_cover && cell.saved_cover.length) { cell.adjusted = true; cell.cover_for = cell.saved_cover.slice(); }
        });
      });
      roster.weeks.forEach(function (week, wi) {
        var prev = wi > 0 ? roster.weeks[wi - 1] : null;
        function working(w, key) {
          return w.days.some(function (dd) { var c = w.cells.get(cellKey(key, dd)); return c && c.kind === 'shift'; });
        }
        var awayOn = {};
        week.days.forEach(function (d) {
          var away = [];
          roster.staff_keys.forEach(function (ks) {
            var st = ks[1];
            if ((st.role !== 'rotating' && st.role !== 'paired') || !st.name) return;
            var c = week.cells.get(cellKey(ks[0], d));
            if (!c || c.kind !== 'leave' || c.text === 'Bank Holiday' || (c.text || '').indexOf('Closed') === 0) return;
            if (working(week, ks[0]) || (prev && working(prev, ks[0]))) away.push(st.name);
          });
          if (away.length) awayOn[d] = away;
        });
        if (!Object.keys(awayOn).length) return;
        roster.staff_keys.forEach(function (ks) {
          var st = ks[1];
          if ((st.role !== 'rotating' && st.role !== 'paired') || !st.name) return;
          // A person's normal shift is the one they have on the days nobody is
          // away. Judging it by "most days of the week" goes wrong as soon as
          // someone covers on more days than they are normal.
          if (week.days.some(function (dd) { var c0 = week.cells.get(cellKey(ks[0], dd)); return c0 && c0.kind === 'shift' && c0.saved_cover && c0.saved_cover.length; })) return;
          var all = [], clean = [];
          // A day the manager changed by hand (a swap, an adjusted shift) says
          // nothing about the person's normal shift.
          var manualDay = function (dd) {
            return inputs.overrides.some(function (o) { return o.note && o.name === st.name && o.end && o.start <= dd && dd <= o.end; });
          };
          week.days.forEach(function (dd) {
            var c = week.cells.get(cellKey(ks[0], dd));
            if (c && c.kind === 'shift') { all.push(c.slot); if (!awayOn[dd] && !manualDay(dd)) clean.push(c.slot); }
          });
          var pool = clean.length ? clean : all;
          if (!pool.length) return;
          var order = [], counts = {};
          pool.forEach(function (sl) { if (!(sl in counts)) { counts[sl] = 0; order.push(sl); } counts[sl]++; });
          var usual = order[0];
          order.forEach(function (sl) { if (counts[sl] > counts[usual]) usual = sl; });
          week.days.forEach(function (dd) {
            var cell = week.cells.get(cellKey(ks[0], dd));
            if (cell && cell.kind === 'shift' && awayOn[dd] && !cell.adjusted && cell.slot !== usual) {
              cell.adjusted = true; cell.cover_for = awayOn[dd].slice();
            }
          });
        });
      });
    }

    // A day a new change opens starts from everyone's saved shift (the repair
    // below still moves whoever cover truly needs), instead of a fresh weekly
    // solve that would reshuffle people who were never affected.
    var soft = {};
    for (var wk = 0; wk < inputs.settings.weeks; wk++) {
      for (var off = 0; off < NDAYS; off++) {
        var d0 = addDays(inputs.settings.roster_start, wk * 7 + off);
        var softOn = (softRanges || touchedRanges).some(function (r) { return r[0] <= d0 && d0 <= r[1]; });
        if (!softOn) continue;
        inputs.staff.forEach(function (st0) {
          if (st0.role !== 'rotating' || !st0.name) return;
          if (freeNames && freeNames[st0.name] && (freeRanges || []).some(function (r) { return r[0] <= d0 && d0 <= r[1]; })) return;
          var sl0 = (lockedRoster[st0.name] || {})[d0];
          if (sl0) { (soft[st0.name] = soft[st0.name] || {})[d0] = sl0; }
        });
      }
    }
    inputs = Object.assign({}, inputs, { soft_slots: soft, lookahead: lockedRoster, cover_notes: lockedCovers || {} });

    // Keep a manually swapped / adjusted shift coloured for as long as the
    // adjustment exists (it is saved into the roster at once, so it would
    // otherwise look unchanged).
    function markManual(roster) {
      inputs.overrides.forEach(function (o) {
        if (!o.note || !o.slot || !o.end) return;
        roster.weeks.forEach(function (week) {
          week.days.forEach(function (d) {
            if (d < o.start || d > o.end) return;
            roster.staff_keys.forEach(function (ks) {
              if (ks[1].name !== o.name) return;
              var cell = week.cells.get(cellKey(ks[0], d));
              if (cell && cell.kind === 'shift' && cell.slot === o.slot) { cell.adjusted = true; cell.note = o.note; }
            });
          });
        });
      });
    }

    var MAX_ROUNDS = 10;
    var pins = [];
    var roster = buildRoster(inputs);
    for (var i = 0; i < MAX_ROUNDS; i++) {
      var newCorrections = findCorrections(roster);
      if (!newCorrections.length) { clearStaleAdjusted(roster); markChanges(roster); markCover(roster); markManual(roster); return roster; }
      pins = pins.concat(newCorrections);
      var protectedInputs = Object.assign({}, inputs, { overrides: inputs.overrides.concat(pins) });
      roster = buildRoster(protectedInputs);
    }
    clearStaleAdjusted(roster);
    markChanges(roster);
    markCover(roster);
    markManual(roster);
    return roster;
  }

  // ---------------------------------------------------------------- top-level build + diff
  // `historySeed`/`lastSlotSeed` default to empty - each build's 4 weeks
  // balanced fairly among themselves, matching the app's own Fairness
  // screen - but a manager can hand in what the team actually just
  // finished working (the paper roster from the week right before this
  // build's own start) so week 1 doesn't blindly repeat it. Same shape as
  // Inputs.history/last_slot: {name: {slot: count}} and {name: slot}.
  // `priorWeeks` ({mondayIso: {duty: [people]}}, the archived
  // rosterHistory weeks) lets the duty rota's no-repeat rule see back past
  // the start of this build's own window.
  function build(staffDocs, leaveDocs, transferDocs, rosterStartIso, dutyOverrideDocs, historySeed, lastSlotSeed, priorWeeks, priorSlots, closureDays) {
    var settings = buildSettings(rosterStartIso);
    settings.closure_days = Object.assign({}, settings.closure_days, closureDays || {});
    var inputs = buildInputsFromDb(settings, staffDocs, leaveDocs, transferDocs, historySeed || {}, lastSlotSeed || {}, dutyOverrideDocs, priorSlots);
    var roster = buildRoster(inputs);
    var dutyWeeks = buildDutyRoster(inputs, roster, priorWeeks || {});
    var summary = summaryJson(inputs, roster);
    summary.duties = dutiesJson(inputs, dutyWeeks);
    summary.fairness = fairnessJson(inputs, roster, dutyWeeks);
    return { inputs: inputs, roster: roster, dutyWeeks: dutyWeeks, summary: summary };
  }

  // Same as build(), but pins every day outside touchedRanges back to
  // lockedRoster (see buildProtectedRoster above) - the normal path once
  // the app has a lockedRoster to protect; build() stays as-is for
  // callers (e.g. a staff add/remove, which deliberately reopens
  // everything) that want the plain, unprotected computation.
  function buildProtected(staffDocs, leaveDocs, transferDocs, rosterStartIso, dutyOverrideDocs, historySeed, lastSlotSeed, lockedRoster, touchedRanges, lockedDuties, priorWeeks, highlightRanges, priorSlots, freeNames, freeRanges, dutyTouchedRanges, softRanges, closureDays, lockedCovers) {
    var settings = buildSettings(rosterStartIso);
    settings.closure_days = Object.assign({}, settings.closure_days, closureDays || {});
    var inputs = buildInputsFromDb(settings, staffDocs, leaveDocs, transferDocs, historySeed || {}, lastSlotSeed || {}, dutyOverrideDocs, priorSlots);
    var roster = buildProtectedRoster(inputs, lockedRoster || {}, touchedRanges || [], highlightRanges, freeNames, freeRanges, softRanges, lockedCovers);
    var dutyWeeks = buildProtectedDutyRoster(inputs, roster, lockedDuties || {}, dutyTouchedRanges || touchedRanges || [], priorWeeks || {});
    var summary = summaryJson(inputs, roster);
    summary.duties = dutiesJson(inputs, dutyWeeks);
    summary.fairness = fairnessJson(inputs, roster, dutyWeeks);
    return { inputs: inputs, roster: roster, dutyWeeks: dutyWeeks, summary: summary };
  }

  function peopleByWeek(roster) {
    return roster.weeks.map(function (week) {
      var people = {};
      roster.staff_keys.forEach(function (ks) {
        var key = ks[0], st = ks[1];
        if (st.role === 'blank' || !st.name) return;
        people[st.name] = week.days.map(function (d) { return (week.cells.get(cellKey(key, d)) || {}).text || ''; });
      });
      return people;
    });
  }
  // Per week, not a flat list across all 4 - the least-done-first fairness
  // rebalancing can genuinely ripple into later weeks the viewer isn't
  // currently looking at, and flattening that hid which week each change
  // was actually in (looked like everyone changed "now" when only this
  // week's person actually did).
  function diffRosters(beforeRoster, afterRoster, changedName) {
    if (!beforeRoster) return [];
    var beforeWeeks = peopleByWeek(beforeRoster);
    var afterWeeks = peopleByWeek(afterRoster);
    return afterWeeks.map(function (ap, wi) {
      var bp = beforeWeeks[wi] || {};
      var changed = [];
      for (var name in ap) {
        if (name === changedName) continue;
        var b = bp[name], a = ap[name];
        if (!b || a.join('|') !== b.join('|')) changed.push(name);
      }
      return changed;
    });
  }

  global.RosterEngine = {
    build: build,
    buildProtected: buildProtected,
    buildSettings: buildSettings,
    buildInputsFromDb: buildInputsFromDb,
    buildRoster: buildRoster,
    buildProtectedRoster: buildProtectedRoster,
    extractLockedSlots: extractLockedSlots,
    extractCoverNotes: extractCoverNotes,
    buildDutyRoster: buildDutyRoster,
    REPEAT_GAP_WEEKS: REPEAT_GAP_WEEKS,
    extractLockedDuties: extractLockedDuties,
    buildProtectedDutyRoster: buildProtectedDutyRoster,
    summaryJson: summaryJson,
    dutiesJson: dutiesJson,
    fairnessJson: fairnessJson,
    diffRosters: diffRosters,
    mondayOfWeek: mondayOfWeek,
    addDays: addDays,
    dutyPool: dutyPool,
    weeklySlot: weeklySlot,
    presentMostOfWeek: presentMostOfWeek,
    shiftLabel: shiftLabel,
    DUTY_SLOTS: DUTY_SLOTS,
    DUTY_ELIGIBLE_SLOTS: DUTY_ELIGIBLE_SLOTS,
  };
})(typeof window !== 'undefined' ? window : global);
