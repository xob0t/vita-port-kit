using System;
using System.Globalization;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Threading;
using UnityEngine;

// The PS Vita's CPU, GPU, bus and GPU crossbar clocks. The player's start applies the project's power mode (C),
// which sets the ARM cores to 333 MHz, whatever was set before (an overclocking plugin's 500, say). The KitClock
// plugin (Media/Plugins/KitClock.suprx, the kit's native/clock) calls the system's scePowerSet*ClockFrequency, which
// the SDK's stubs lack. A background thread checks the clocks every 2 s and sets them again when they are off target
// (after a suspend, or a power mode change).
//   -kit-cpu-mhz <n>   the ARM clock to keep, in MHz (default 444, the highest an application may
//                       set: 500 fails with 0x802B0000 even with PSVshell, and falls back to 444;
//                       0 leaves the power mode's 333). Only raised: a higher clock (PSVshell's 500) is left.
//   -kit-gpu-mhz <n>   the GPU core clock to keep: 41, 55, 111, 166 or 222 MHz, the values the system
//                       takes from an application (scePowerSetGpuClockFrequency, NID 0x717DB06C in
//                       vita-headers' db). Default 222: the power mode leaves 166, and a GPU-bound frame
//                       gets that much faster at 222; 0 leaves the power mode's.
//   -kit-xbar-mhz <n>  the GPU crossbar clock to keep, 111 or 166 MHz (scePowerSetGpuXbarClockFrequency,
//                       0xA7739DBE); default 0, left as it is.
// A port's test cycles can change them on the way (SetGpu; Change: cpumhz=<mhz>, the ARM clock set to exactly that,
// lower included, at most 444; xbarmhz=<mhz>, 0 stops keeping). Describe gives the clocks for a log line.
// The CLOCK log lines give the clocks at start (the bus's too: an application can't set it) and before and after
// each change.
// Sleep and resume (PowerWatch.cs): setting the clocks while the system is still restoring its power state after a
// wake can hang the console. The keeper combines three guards:
// - It makes no set while PowerWatch.Hold: the app paused or unfocused, or less than -kit-clock-settle seconds
//   (default 5, counted on Stopwatch) past a resume, refocus or RTC wake.
// - It watches the RTC (PowerWatch.Wall) itself: a 2 s wait more than KeeperGap (1 s) late or stepped back starts a
//   hold. Each check is stamped with PowerWatch.Epoch and PowerWatch.Wall before anything that can block, and right
//   before (and after) each set Blocked checks PowerWatch.Hold, Stale (stamp over 1 s old or stepped back by the RTC)
//   and PowerWatch.Epoch != checkEpoch, catching a suspend mid-check before Unity's focus event arrives and in Vita3K.
// - A clock found off target is set only once it has stayed at that same off-target reading for Settle seconds in
//   the keeper's own 2 s checks (which also waits out a restore if the RTC is unavailable). A clock whose reading
//   changes restarts the wait, and each set checks that the clock still reads what its wait counted. A keeper set
//   that doesn't take (when not cut by a hold or suspend) counts as a failure; the keeper stops keeping that clock
//   after MaxFailures consecutive failures.
// A check that throws is skipped and logged (again only when the exception type changes), and the keeper goes on.
// Lines: "keeper back after <s> s", "held" once per hold, "hold over", "check cut by a suspend", "off target ...,
// setting in <s> s" when a clock is first found off, "reset" when it sets them, and "check failed".
// VITAKIT_CLOCK_NO_HOLD: the keeper without the sleep and resume hold (no PowerWatch): it checks every 2 s whatever
// happens.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class Clock
    {
        const int DefaultMhz = 444;
        const int DefaultGpuMhz = 222;
        static readonly int[] GpuSteps = { 41, 55, 111, 166, 222 };
        static readonly int[] XbarSteps = { 111, 166 };
        // The clocks set to a fixed value: GPU, crossbar.
        const int Gpu = 0, Xbar = 1;
        static readonly string[] Names = { "GPU", "crossbar" };
        static readonly int[] fixedTarget = new int[2];
        static readonly bool[] keepFixed = new bool[2];
        static int target;
        static bool keepArm, armExact;
        static readonly object gate = new object();
        static Thread keeper;

        [DllImport("KitClock")] static extern int KitClockSetArm(int mhz);
        [DllImport("KitClock")] static extern int KitClockGetArm();
        [DllImport("KitClock")] static extern int KitClockSetGpu(int mhz);
        [DllImport("KitClock")] static extern int KitClockGetGpu();
        [DllImport("KitClock")] static extern int KitClockGetBus();
        [DllImport("KitClock")] static extern int KitClockSetXbar(int mhz);
        [DllImport("KitClock")] static extern int KitClockGetXbar();

        // From Diag.Install (a RuntimeInitializeOnLoadMethod: the build lists those, so quickcode can't add one).
        internal static void Install()
        {
            if (Application.platform == RuntimePlatform.PSP2) Start();
        }

        // Apart from Install: Mono binds a method's P/Invoke calls as it compiles the method, so with these calls in
        // Install a Windows player looked for the KitClock library at every start (twelve "Fallback handler
        // could not load library" lines).
        [MethodImpl(MethodImplOptions.NoInlining)]
        static void Start()
        {
            string[] args = ProbeFiles.Args;
            target = KitFlags.Int(args, "-kit-cpu-mhz", DefaultMhz);
            fixedTarget[Gpu] = KitFlags.Int(args, "-kit-gpu-mhz", DefaultGpuMhz);
            fixedTarget[Xbar] = KitFlags.Int(args, "-kit-xbar-mhz", 0);
            for (int which = Gpu; which <= Xbar; which++)
                if (fixedTarget[which] > 0 && !Allowed(which, fixedTarget[which]))
                {
                    Debug.Log("CLOCK: " + Names[which] + " " + fixedTarget[which] + " MHz is not allowed (" + Steps(which) + ")");
                    fixedTarget[which] = 0;
                }
            try { Debug.Log("CLOCK start: bus " + KitClockGetBus() + " MHz, crossbar " + KitClockGetXbar() + " MHz"); }
            catch (Exception e) { Debug.Log("CLOCK: no bus clock in the KitClock plugin (" + e.GetType().Name + ")"); }
            lock (gate)
            {
                keepArm = target > 0 && Apply("start");
                for (int which = Gpu; which <= Xbar; which++)
                    keepFixed[which] = fixedTarget[which] > 0 && ApplyFixed(which, "start");
            }
            EnsureKeeper();
        }

        static bool Allowed(int which, int mhz)
        {
            return Array.IndexOf(which == Gpu ? GpuSteps : XbarSteps, mhz) >= 0;
        }

        static string Steps(int which)
        {
            return which == Gpu ? "41, 55, 111, 166 or 222" : "111 or 166";
        }

        static void EnsureKeeper()
        {
            lock (gate)
            {
                if (keeper != null || !(keepArm || keepFixed[Gpu] || keepFixed[Xbar])) return;
                keeper = new Thread(Keep) { IsBackground = true, Name = "KitClock" };
                keeper.Start();
            }
        }

        const int WaitMs = 2000;

#if VITAKIT_CLOCK_NO_HOLD
        static void Keep()
        {
            while (true)
            {
                Thread.Sleep(WaitMs);
                lock (gate)
                {
                    if (keepArm) keepArm = Apply(null);
                    for (int which = Gpu; which <= Xbar; which++)
                        if (keepFixed[which]) keepFixed[which] = ApplyFixed(which, null);
                }
            }
        }
#else
        // The keeper's 2 s wait this much late (or stepped back) by the wall clock counts as a wake: Stale's limit.
        const double KeeperGap = 1.0;

        // When the keeper's current check started (PowerWatch.Wall ticks), and PowerWatch.Epoch just before that read.
        [ThreadStatic] static long checkStarted;
        [ThreadStatic] static int checkEpoch;

        // The keeper's current check started over a second ago by the wall clock, or the clock now reads before it
        // (stepped back, a time sync at a wake): the app was suspended part way through it.
        static bool Stale()
        {
            if (Thread.CurrentThread != keeper) return false;
            long age = PowerWatch.Wall() - checkStarted;
            return age < 0 || age > TimeSpan.TicksPerSecond;
        }

        // On the keeper's thread, just before each set and after it before its result is believed: a hold is on, the
        // check went stale by the RTC, or any hold started since the check began (PowerWatch.Epoch moved: pause/focus
        // on the main thread, or a watcher's wake), even one already over. The main thread's sets (start, test-cycle
        // changes) aren't held.
        static bool Blocked()
        {
            return Thread.CurrentThread == keeper && (PowerWatch.Hold || Stale() || PowerWatch.Epoch != checkEpoch);
        }

        // The checks a clock must stay off target in before the keeper sets it: Settle seconds of its 2 s waits.
        static int SettleChecks()
        {
            return (int)Math.Ceiling(PowerWatch.Settle * 1000.0 / WaitMs);
        }

        // The keeper's state per clock (Gpu, Xbar, then ArmSlot), under gate: the clock's last reading (a set goes
        // ahead only while the clock still reads what its settle wait was counted on), the checks in a row it has read
        // that same off-target value, and the keeper's sets in a row that didn't take (after MaxFailures it stops
        // keeping that clock; one, such as a suspend between the set and its read-back, doesn't stop it).
        const int ArmSlot = 2;
        const int MaxFailures = 3;
        static readonly int[] seen = new int[3], offChecks = new int[3], failures = new int[3];

        static string SlotName(int slot)
        {
            return slot == ArmSlot ? "ARM" : Names[slot];
        }

        static bool Kept(int slot)
        {
            return slot == ArmSlot ? keepArm : keepFixed[slot];
        }

        static void StopKeeping(int slot)
        {
            if (slot == ArmSlot) keepArm = false;
            else keepFixed[slot] = false;
        }

        // Reads the clock (noting it in seen) and says whether it is off target. Reads only.
        static bool ReadOff(int slot, out int goal)
        {
            if (slot == ArmSlot)
            {
                goal = target;
                seen[slot] = KitClockGetArm();
                return armExact ? seen[slot] != target : seen[slot] < target;
            }
            goal = fixedTarget[slot];
            seen[slot] = GetFixed(slot);
            return seen[slot] != goal;
        }

        static void Keep()
        {
            long last = PowerWatch.Wall();
            bool held = false;
            string failing = null;  // the exception type of the checks failing in a row, null while they work
            while (true)
            {
                Thread.Sleep(WaitMs);
                checkEpoch = PowerWatch.Epoch;  // before the clock reading: a hold that starts after it moves the epoch
                long now = PowerWatch.Wall();
                double gap = PowerWatch.Seconds(last, now) - (WaitMs / 1000.0);
                last = now;
                checkStarted = now;
                try
                {
                    if (Math.Abs(gap) >= KeeperGap)  // late, or the wall clock stepped back
                    {
                        PowerWatch.Resumed();
                        Debug.Log("CLOCK keeper back after " + gap.ToString("F1", CultureInfo.InvariantCulture) + " s at " + PowerWatch.Now() +
                                  ": no scePower call for " + PowerWatch.Settle.ToString("F0", CultureInfo.InvariantCulture) + " s");
                        held = true;
                        lock (gate) Array.Clear(offChecks, 0, offChecks.Length);
                        continue;
                    }
                    if (PowerWatch.Hold)
                    {
                        if (!held) Debug.Log("CLOCK held at " + PowerWatch.Now() + " (app paused, unfocused or just resumed)");
                        held = true;
                        lock (gate) Array.Clear(offChecks, 0, offChecks.Length);
                        continue;
                    }
                    string over = null;
                    lock (gate)
                    {
                        // Logged after the sets: a log write that blocks (-kit-log-sync on a slow card) would make
                        // the check stale before them.
                        if (held) over = "CLOCK hold over at " + PowerWatch.Now() + ", the clocks were " + (Describe() ?? "?");
                        held = false;
                        // Each clock on its own: its settle wait counts the checks in a row that read it at the same off
                        // value, so a fresh reset (a resume) starts it again, and one clock can't hold up another.
                        int settleChecks = SettleChecks();
                        for (int slot = 0; slot < 3; slot++)
                        {
                            if (Blocked()) break;
                            int lastSeen = seen[slot], goal;
                            if (!Kept(slot) || !ReadOff(slot, out goal))
                            {
                                offChecks[slot] = 0;
                                continue;
                            }
                            if (offChecks[slot] > 0 && seen[slot] != lastSeen) offChecks[slot] = 0;
                            if (++offChecks[slot] == 1 && settleChecks > 0)
                                Debug.Log("CLOCK off target: " + SlotName(slot) + " " + seen[slot] + " MHz (target " + goal + "); setting in " +
                                          PowerWatch.Settle.ToString("F0", CultureInfo.InvariantCulture) + " s unless the app is suspended (a resume resets it)");
                            if (offChecks[slot] <= settleChecks) continue;
                            if (Blocked()) break;
                            offChecks[slot] = 0;
                            bool took = slot == ArmSlot ? Apply(null) : ApplyFixed(slot, null);  // they reset failures
                            if (Blocked())
                            {
                                Array.Clear(offChecks, 0, offChecks.Length);
                                break;
                            }
                            if (!took && ++failures[slot] >= MaxFailures)
                            {
                                StopKeeping(slot);
                                Debug.Log("CLOCK: " + SlotName(slot) + " not kept after " + MaxFailures + " sets in a row that didn't take");
                            }
                        }
                    }
                    if (over != null) Debug.Log(over);
                    if (Stale())
                    {
                        PowerWatch.Resumed();
                        Debug.Log("CLOCK check cut by a suspend at " + PowerWatch.Now() + ": no scePower call for " +
                                  PowerWatch.Settle.ToString("F0", CultureInfo.InvariantCulture) + " s");
                        lock (gate) Array.Clear(offChecks, 0, offChecks.Length);
                        held = true;
                    }
                    failing = null;
                }
                catch (Exception exception)
                {
                    // Skipped; the next pass tries again. A check that failed across a wake starts a hold.
                    if (Stale())
                    {
                        PowerWatch.Resumed();
                        held = true;
                    }
                    lock (gate) Array.Clear(offChecks, 0, offChecks.Length);
                    string type = exception.GetType().Name;
                    if (type != failing)
                    {
                        try { Debug.Log("CLOCK check failed at " + PowerWatch.Now() + " (" + type + ": " + exception.Message + "); trying again every 2 s"); }
                        catch (Exception) { }
                    }
                    failing = type;
                }
            }
        }
#endif

        static int GetFixed(int which)
        {
            return which == Gpu ? KitClockGetGpu() : KitClockGetXbar();
        }

        static int SetFixed(int which, int mhz)
        {
            return which == Gpu ? KitClockSetGpu(mhz) : KitClockSetXbar(mhz);
        }

        // A fixed clock at its target (set when different, logged when it changes); false when the
        // plugin lacks the function or the system refuses the value.
        static bool ApplyFixed(int which, string why)
        {
            int goal = fixedTarget[which];
            try
            {
                int before = GetFixed(which);
                if (before == goal)
                {
                    if (why != null) Debug.Log("CLOCK " + why + ": " + Names[which] + " " + before + " MHz, target " + goal);
                    return true;
                }
#if !VITAKIT_CLOCK_NO_HOLD
                bool keeping = Thread.CurrentThread == keeper;
                // The keeper: no set when the clock no longer reads what its settle wait counted (a reset since), or
                // after a resume or refocus; it checks again later.
                if (keeping && (before != seen[which] || Blocked())) return true;
#endif
                int result = SetFixed(which, goal);
                int after = GetFixed(which);
                Debug.Log("CLOCK " + (why ?? "reset") + ": " + Names[which] + " " + before + " -> " + after + " MHz (target " + goal
                    + (result != 0 ? ", error 0x" + result.ToString("X8") : "") + ")");
                bool took = result == 0 && after == goal;
#if !VITAKIT_CLOCK_NO_HOLD
                if (keeping)
                {
                    // A suspend or a hold during the set: its result says nothing; kept, tried again later.
                    if (Blocked()) return true;
                    if (took) failures[which] = 0;
                }
#endif
                return took;
            }
            catch (Exception e)
            {
                Debug.Log("CLOCK: no " + Names[which] + " clock in the KitClock plugin (" + e.GetType().Name + ": " + e.Message + ")");
                return false;
            }
        }

        // For the probe's heartbeat-style lines: "arm/gpu/bus/xbar" in MHz, or null without the plugin.
        internal static string Describe()
        {
            if (Application.platform != RuntimePlatform.PSP2) return null;
            try { return DescribeNative(); }
            catch (Exception) { return null; }
        }

        // Apart, as Mono looks the plugin up when it compiles a caller (see Start).
        [MethodImpl(MethodImplOptions.NoInlining)]
        static string DescribeNative()
        {
            string clocks = KitClockGetArm() + "/" + KitClockGetGpu();
            try { clocks += "/" + KitClockGetBus() + "/" + KitClockGetXbar(); }
            catch (Exception) { }
            return clocks;
        }

        // A test cycle's gpu=<mhz>: one change of the GPU clock, kept from then on.
        internal static void SetGpu(int mhz)
        {
            SetKept(Gpu, mhz);
        }

        static void SetKept(int which, int mhz)
        {
            if (Application.platform != RuntimePlatform.PSP2) return;
            lock (gate)
            {
                if (mhz == 0)
                {
                    keepFixed[which] = false;
                    Debug.Log("CLOCK change: " + Names[which] + " no longer kept");
                    return;
                }
                if (!Allowed(which, mhz))
                {
                    Debug.Log("CLOCK: " + Names[which] + " " + mhz + " MHz is not allowed (" + Steps(which) + ")");
                    return;
                }
                fixedTarget[which] = mhz;
#if !VITAKIT_CLOCK_NO_HOLD
                failures[which] = offChecks[which] = 0;  // a new target: the keeper's counts start afresh
#endif
                keepFixed[which] = ApplyFixed(which, "change");
            }
            EnsureKeeper();
        }

        // The test cycles' clock keys: cpumhz=, xbarmhz=; false for other keys.
        internal static bool Change(string key, string value)
        {
            if (key != "cpumhz" && key != "xbarmhz") return false;
            int mhz;
            if (!int.TryParse(value, NumberStyles.Integer, CultureInfo.InvariantCulture, out mhz) || mhz < 0)
            {
                Debug.Log("CLOCK: " + key + " takes a number of MHz, not " + value);
                return true;
            }
            if (key == "xbarmhz") SetKept(Xbar, mhz);
            else if (Application.platform == RuntimePlatform.PSP2)
            {
                if (mhz > DefaultMhz)
                {
                    Debug.Log("CLOCK: cpumhz is at most " + DefaultMhz + ", not " + mhz);
                    return true;
                }
                lock (gate)
                {
                    target = mhz;
                    armExact = true;
#if !VITAKIT_CLOCK_NO_HOLD
                    failures[ArmSlot] = offChecks[ArmSlot] = 0;  // as in SetKept
#endif
                    keepArm = mhz > 0 && Apply("change");
                }
                EnsureKeeper();
            }
            return true;
        }

        // Sets the clock when it is below the target (or, after cpumhz=, when it is anything else); false
        // when the plugin is missing or the system doesn't take the clock.
        static bool Apply(string why)
        {
            try
            {
                int before = KitClockGetArm();
                if (before == target || (before > target && !armExact))
                {
                    if (why != null) Debug.Log("CLOCK " + why + ": ARM " + before + " MHz, target " + target);
                    return true;
                }
#if !VITAKIT_CLOCK_NO_HOLD
                bool keeping = Thread.CurrentThread == keeper;
                if (keeping && (before != seen[ArmSlot] || Blocked())) return true;  // as in ApplyFixed
#endif
                int result = KitClockSetArm(target);
                int after = KitClockGetArm();
                Debug.Log("CLOCK " + (why ?? "reset") + ": ARM " + before + " -> " + after + " MHz (target " + target
                    + (result != 0 ? ", error 0x" + result.ToString("X8") : "") + ")");
#if !VITAKIT_CLOCK_NO_HOLD
                // The keeper sets a target that start (or a change) already settled: a read-back that misses it (a
                // suspend between the set and the read) counts as a failure (Keep), unless a hold or suspend began
                // during the set; the target stays.
                if (keeping)
                {
                    if (Blocked()) return true;
                    bool took = result == 0 && after == target;
                    if (took) failures[ArmSlot] = 0;
                    return took;
                }
#endif
                // A clock set exactly stops being kept when the system (or another plugin) holds another.
                if (armExact) return result == 0 && after == target;
                // A target the system refuses would log every 2 s: keep what it allows, or stop.
                if (after <= before)
                {
                    // An application can set at most 444 (0x802B0000 above it); 500 needs a kernel plugin.
                    if (target <= DefaultMhz) return false;
                    target = DefaultMhz;
                    return Apply(why);
                }
                if (after < target) target = after;
                return true;
            }
            catch (Exception e)
            {
                Debug.Log("CLOCK: no KitClock plugin (" + e.GetType().Name + ": " + e.Message + ")");
                return false;
            }
        }
    }
}
