using System;
using System.Diagnostics;
using System.Globalization;
using UnityEngine;
using Debug = UnityEngine.Debug;

// Sleep and resume on the PS Vita. The system suspends the whole app when the power button is pressed and
// resumes it on wake. Setting the clocks (scePowerSet*ClockFrequency) while the system is still restoring
// its power state after a wake can hang the console.
// Unity 2018.2 on the PS Vita sends no OnApplicationPause and no focus off before a sleep, only
// OnApplicationFocus(true) after the wake. Its IL2CPP runtime also leaves GetSystemTimeAsFileTime
// unimplemented so DateTime.Now and DateTime.UtcNow stay frozen at 1 January 1601 (Saves.cs), while process
// time (Stopwatch, Thread.Sleep, realtimeSinceStartup) stands still while the console sleeps. This module
// tracks Unity's pause and focus events and times the post-resume settle period on a Stopwatch:
//   KIT_POWER pause on|off, focus on|off    Unity's OnApplicationPause / OnApplicationFocus (t=realtimeSinceStartup)
// Hold, which Clock's keeper tests before each set: true while the app is paused or unfocused, and for Settle
// seconds after it is resumed or refocused. Settle is counted on a Stopwatch from that event, which arrives
// after the wake when process time runs again. Clock.cs pairs this with a per-clock settle wait for the
// moments before Unity's event fires.
//   -kit-clock-settle <s>   the wait after a resume before the keeper sets the clocks again (default 5, max 3600)
//   -kit-power-log off      no KIT_POWER lines (the hold stays)
// Started from Diag.Install, before Clock. Off the PS Vita: nothing.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public class PowerWatch : MonoBehaviour
    {
        const double DefaultSettle = 5.0;
        const float MaxSettle = 3600f;

        static bool started, quiet;
        static volatile bool paused, unfocused;
        static readonly object holdGate = new object();
        static readonly Stopwatch clock = Stopwatch.StartNew();
        static long resumedAt = -1;  // clock's ticks at the last resume or refocus, -1 before any; holdGate
        static double settle = DefaultSettle;  // written once, at Install

        // The hold after a resume, in seconds (-kit-clock-settle).
        public static double Settle
        {
            get { return settle; }
        }

        // True while the app is paused or unfocused, or within Settle seconds of being resumed or refocused.
        public static bool Hold
        {
            get
            {
                if (paused || unfocused) return true;
                lock (holdGate)
                    return resumedAt >= 0 && (clock.ElapsedTicks - resumedAt) < settle * Stopwatch.Frequency;
            }
        }

        // Starts (or restarts) the Settle seconds after a resume or refocus.
        public static void Resumed()
        {
            lock (holdGate) resumedAt = clock.ElapsedTicks;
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
            string[] args = ProbeFiles.Args;
            float value = KitFlags.Number(args, "-kit-clock-settle", (float)DefaultSettle);
            if (!(value >= 0f && value <= MaxSettle))  // NaN fails both
            {
                Debug.Log("KIT_POWER -kit-clock-settle takes seconds, 0 to " + MaxSettle + "; " + DefaultSettle + " kept");
                value = (float)DefaultSettle;
            }
            settle = value;
            quiet = KitFlags.Value(args, "-kit-power-log") == "off";
            var host = new GameObject("KitPowerWatch");
            host.hideFlags = HideFlags.HideAndDontSave;
            DontDestroyOnLoad(host);
            host.AddComponent<PowerWatch>();
            Line("KIT_POWER watching (clock settle " + settle.ToString("F1", CultureInfo.InvariantCulture) + " s)");
        }

        void OnApplicationPause(bool pause)
        {
            if (!pause) Resumed();  // before the flag clears, so Hold never reads false in between
            paused = pause;
            Line("KIT_POWER pause " + (pause ? "on" : "off") + " (t=" + Time.realtimeSinceStartup.ToString("F1", CultureInfo.InvariantCulture) +
                 ", frame " + Time.frameCount + ")");
        }

        void OnApplicationFocus(bool focus)
        {
            if (focus) Resumed();  // before the flag clears, so Hold never reads false in between
            unfocused = !focus;
            Line("KIT_POWER focus " + (focus ? "on" : "off") + " (t=" + Time.realtimeSinceStartup.ToString("F1", CultureInfo.InvariantCulture) +
                 ", frame " + Time.frameCount + ")");
        }
    }
}
