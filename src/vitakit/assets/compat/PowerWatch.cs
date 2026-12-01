using System;
using System.Diagnostics;
using System.Globalization;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Threading;
using UnityEngine;
using Debug = UnityEngine.Debug;

// Sleep and resume on the PS Vita. The system suspends the whole app when the power button is pressed and
// resumes it on wake. Setting the clocks (scePowerSet*ClockFrequency) while the system is still restoring
// its power state after a wake can hang the console.
// Unity 2018.2 on the PS Vita sends no OnApplicationPause and no focus off before a sleep, only
// OnApplicationFocus(true) after the wake (and Vita3K sends no focus events at all). Its IL2CPP runtime also
// leaves GetSystemTimeAsFileTime unimplemented so DateTime.Now and DateTime.UtcNow stay frozen at 1 January
// 1601 (Saves.cs), while process time (Stopwatch, Thread.Sleep, realtimeSinceStartup) stands still while the
// console sleeps. This module combines both wake detection mechanisms:
// - Unity's OnApplicationPause / OnApplicationFocus events, with a Stopwatch-timed post-resume settle window
//   (monotonic, avoiding Vita's frozen DateTime.UtcNow and unaffected by RTC time syncs).
// - The console's real-time clock (sceRtcGetCurrentTick via [DllImport("__Internal")], which libil2cpp's
//   os/PSP2/Time.cpp already links), watched from a background thread (KitPower) and from Update to catch
//   wall-clock jumps (or steps back) across a suspend before Unity's focus event arrives and in Vita3K.
//   If the RTC fails (logged once), Wall falls back to the process Stopwatch so holds still work via focus/pause.
//   On non-PS Vita platforms (Windows), the RTC import is never touched (NoInlining + Vita platform guard).
// Log lines (times of day are UTC):
//   KIT_POWER pause on|off, focus on|off       Unity's OnApplicationPause / OnApplicationFocus
//   KIT_POWER thread back after <s> s          background thread saw the wall clock jump
//   KIT_POWER main thread back after <s> s     main thread's first Update after a wall-clock jump
// Hold, which Clock's keeper and Trophies' worker test: true while the app is paused or unfocused, while a
// Resumed call is under way, and for Settle seconds (counted on Stopwatch) after any resume, refocus or
// detected RTC wake. Epoch increments whenever any hold begins, so Clock's keeper can detect a wake or focus
// change that started mid-check right before calling scePower*.
//   -kit-clock-settle <s>   the wait after a resume before the keeper sets the clocks again (default 5, max 3600)
//   -kit-power-log off      no KIT_POWER lines (the watching and the hold stay)
// Started from Diag.Install, before Clock. Off the PS Vita: nothing.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public class PowerWatch : MonoBehaviour
    {
        // A jump of the wall clock this much past the thread's or frame's own wait counts as a suspend.
        const double GapSeconds = 4.0;
        const double DefaultSettle = 5.0;
        const float MaxSettle = 3600f;

        static bool started, quiet;
        static volatile bool onVita, noRtc;
        static volatile bool paused, unfocused;
        static readonly object holdGate = new object();
        static readonly Stopwatch clock = Stopwatch.StartNew();
        static long resumedAt = -1;  // clock's ticks at the last resume, refocus or RTC wake, -1 before any; holdGate
        static int epoch;  // counts the holds started (Resumed, pause on, focus off); Interlocked
        static int resuming;  // Resumed calls under way: Hold is on until resumedAt is stored; Interlocked
        static double settle = DefaultSettle;  // written once, at Install
        // Wall's fallback offset in DateTime ticks, from the RTC reading at Install minus clock.Elapsed.Ticks.
        static long fallbackBase;
        long lastFrame;
        float lastRealtime;

        // The console's real-time clock: microseconds since 1 January 0001, UTC.
        [DllImport("__Internal")] static extern int sceRtcGetCurrentTick(out ulong tick);

        // Apart from Wall: Mono binds a method's P/Invoke calls as it compiles the method, so keeping
        // sceRtcGetCurrentTick behind NoInlining and the Vita platform guard ensures Windows never touches it.
        [MethodImpl(MethodImplOptions.NoInlining)]
        static long Rtc()
        {
            ulong tick;
            if (sceRtcGetCurrentTick(out tick) < 0) return -1;
            if (tick > (ulong)(DateTime.MaxValue.Ticks / 10)) return -1;
            return (long)tick * 10;
        }

        // The wall clock in DateTime ticks (UTC), which runs on while the console sleeps: the real-time clock on the
        // PS Vita. Off the PS Vita, or if the RTC fails (logged once), falls back to the process's Stopwatch: it
        // stands still in a sleep, so only Unity's focus and pause events see one, but it advances monotonically
        // (unlike Vita's frozen DateTime.UtcNow).
        internal static long Wall()
        {
            if (onVita && !noRtc)
            {
                string failure;
                try
                {
                    long ticks = Rtc();
                    if (ticks >= 0) return ticks;
                    failure = "an error";
                }
                catch (Exception e)
                {
                    failure = e.GetType().Name + ": " + e.Message;
                }
                noRtc = true;
                Debug.Log("KIT_POWER no real-time clock (" + failure + "), the process's time instead: only focus and pause events see a sleep");
            }
            return fallbackBase + clock.Elapsed.Ticks;
        }

        // The seconds between two Wall readings.
        internal static double Seconds(long from, long to)
        {
            return (to - from) / (double)TimeSpan.TicksPerSecond;
        }

        // The time of day for the log lines, UTC (the console's time zone is out of reach, as in Saves.cs).
        internal static string Now()
        {
            long ticks = Wall();
            if (ticks < 0 || ticks > DateTime.MaxValue.Ticks) return "?";
            return new DateTime(ticks, DateTimeKind.Utc).ToString("HH:mm:ss", CultureInfo.InvariantCulture);
        }

        // The hold after a resume, in seconds (-kit-clock-settle).
        public static double Settle
        {
            get { return settle; }
        }

        // Goes up each time a hold starts. Clock's keeper notes it as a check starts and makes no set once it has
        // moved (Clock.Blocked), however short the hold was and whenever in the check it began.
        public static int Epoch
        {
            get { return Thread.VolatileRead(ref epoch); }
        }

        // True while the app is paused or unfocused, while a wake is being recorded, or within Settle seconds
        // (by Stopwatch) of a resume, refocus or detected RTC wake.
        public static bool Hold
        {
            get
            {
                if (paused || unfocused || Thread.VolatileRead(ref resuming) > 0) return true;
                lock (holdGate)
                    return resumedAt >= 0 && (clock.ElapsedTicks - resumedAt) < settle * Stopwatch.Frequency;
            }
        }

        // Starts (or restarts) the Settle seconds after a resume, refocus or RTC wake.
        // Epoch goes up before resumedAt is stored and again after, so a check that started on either side of the
        // store sees it move, however short the hold. While a call is under way, Hold is on.
        public static void Resumed()
        {
            Interlocked.Increment(ref resuming);
            try
            {
                Interlocked.Increment(ref epoch);
                lock (holdGate)
                {
                    long now = clock.ElapsedTicks;
                    if (now > resumedAt) resumedAt = now;
                }
                Interlocked.Increment(ref epoch);
            }
            finally
            {
                Interlocked.Decrement(ref resuming);
            }
        }

        static void Line(string text)
        {
            if (!quiet) Debug.Log(text);
        }

        // From Diag.Install (a RuntimeInitializeOnLoadMethod: the build lists those, so quickcode can't add one).
        internal static void Install()
        {
            if (!KitFlags.Vita || started) return;
            started = true;
            onVita = true;
            string[] args = ProbeFiles.Args;
            float value = KitFlags.Number(args, "-kit-clock-settle", (float)DefaultSettle);
            if (!(value >= 0f && value <= MaxSettle))  // NaN fails both
            {
                Debug.Log("KIT_POWER -kit-clock-settle takes seconds, 0 to " + MaxSettle + "; " + DefaultSettle + " kept");
                value = (float)DefaultSettle;
            }
            settle = value;
            fallbackBase = Math.Max(0L, Wall() - clock.Elapsed.Ticks);  // before any thread reads it
            quiet = KitFlags.Value(args, "-kit-power-log") == "off";
            var host = new GameObject("KitPowerWatch");
            host.hideFlags = HideFlags.HideAndDontSave;
            DontDestroyOnLoad(host);
            host.AddComponent<PowerWatch>();
            new Thread(Watch) { IsBackground = true, Name = "KitPower" }.Start();
            Line("KIT_POWER watching at " + Now() + " (clock settle " + settle.ToString("F1", CultureInfo.InvariantCulture) + " s)");
        }

        static void Watch()
        {
            long last = Wall();
            while (true)
            {
                Thread.Sleep(1000);
                long now = Wall();
                double gap = Seconds(last, now) - 1.0;
                last = now;
                if (Math.Abs(gap) < GapSeconds) continue;  // a step back as well (a time sync at a wake)
                Resumed();
                Line("KIT_POWER thread back after " + gap.ToString("F1", CultureInfo.InvariantCulture) + " s at " + Now() +
                     (gap < 0 ? " (the wall clock stepped back)" : ""));
            }
        }

        void Start()
        {
            lastFrame = Wall();
            lastRealtime = Time.realtimeSinceStartup;
        }

        void Update()
        {
            long now = Wall();
            double gap = Seconds(lastFrame, now);
            float realtime = Time.realtimeSinceStartup, step = realtime - lastRealtime;
            lastFrame = now;
            lastRealtime = realtime;
            if (Math.Abs(gap) < GapSeconds) return;
            // Not a long loading frame: the wall clock ran on without the app, or stepped back (a time sync at a wake).
            if (gap < 0 || gap > step + GapSeconds) Resumed();
            Line("KIT_POWER main thread back after " + gap.ToString("F1", CultureInfo.InvariantCulture) + " s at " + Now() + " (frame " +
                 Time.frameCount + ", realtimeSinceStartup +" + step.ToString("F1", CultureInfo.InvariantCulture) + " s)");
        }

        void OnApplicationPause(bool pause)
        {
            if (!pause) Resumed();  // before the flag clears, so Hold never reads false in between
            paused = pause;
            if (pause) Interlocked.Increment(ref epoch);
            Line("KIT_POWER pause " + (pause ? "on" : "off") + " at " + Now() + " (t=" +
                 Time.realtimeSinceStartup.ToString("F1", CultureInfo.InvariantCulture) + ", frame " + Time.frameCount + ")");
        }

        void OnApplicationFocus(bool focus)
        {
            if (focus) Resumed();  // before the flag clears, so Hold never reads false in between
            unfocused = !focus;
            if (!focus) Interlocked.Increment(ref epoch);
            Line("KIT_POWER focus " + (focus ? "on" : "off") + " at " + Now() + " (t=" +
                 Time.realtimeSinceStartup.ToString("F1", CultureInfo.InvariantCulture) + ", frame " + Time.frameCount + ")");
        }
    }
}
