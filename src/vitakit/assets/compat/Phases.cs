using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.Linq;
using System.Text;
using UnityEngine.Experimental.LowLevel;

// Where the engine's frame goes. The console has no sampling profiler, and the heartbeat's ms= is the whole
// frame, of which the game's own code (compat/Prof.cs) is only a part. -kit-phases puts a timestamp between every
// step of Unity's player loop (PlayerLoop: its Initialization, EarlyUpdate, FixedUpdate, PreUpdate, Update,
// PreLateUpdate and PostLateUpdate, and each one's steps, such as Update.ScriptRunBehaviourUpdate, the game's
// Updates, or PostLateUpdate.FinishFrameRendering, the cameras' rendering), and each heartbeat logs the steps that
// took the most, in ms per frame (KIT_PHASES). "(between frames)" is the time from the loop's last step to the next
// frame's first: the wait for vsync, if the engine's present step doesn't wait itself.
//   -kit-phases   the KIT_PHASES lines (with -kit-heartbeat)
// Other modules put steps of their own into the loop here (Hook, before Install), each run just before the named
// step. A hook's time counts in the step before it.
// VITAKIT_PHASES_SKIP_MOUSE: on the PS Vita, PreUpdate.SendMouseEvents is left out of the loop (it casts a ray from
// every camera each frame for OnMouseDown and the like, about 1 ms of a frame, and the console has no mouse);
// -kit-mouse on keeps it.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    // The player loop KitCompat's changes build on. Unity 2018.2 has PlayerLoop.GetDefaultPlayerLoop and SetPlayerLoop
    // but no GetCurrentPlayerLoop, so a change made from the default drops every change before it (a module's own
    // input update steps, then Phases' timing: the pad went dead). Every module that changes the loop starts from
    // Current and ends with Set.
    static class PlayerLoops
    {
        static PlayerLoopSystem current;
        static bool set;

        internal static PlayerLoopSystem Current { get { return set ? current : PlayerLoop.GetDefaultPlayerLoop(); } }

        internal static void Set(PlayerLoopSystem loop)
        {
            current = loop;
            set = true;
            PlayerLoop.SetPlayerLoop(loop);
        }
    }

    public static class Phases
    {
        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
        static readonly double MsPerTick = 1000.0 / Stopwatch.Frequency;
        static readonly Stopwatch clock = Stopwatch.StartNew();
        static readonly List<string> names = new List<string>();
        static long[] sums;
        static int current = -1;
        static long last;

#if VITAKIT_PHASES_SKIP_MOUSE
        // Player loop steps left out on the PS Vita (VITAKIT_PHASES_SKIP_MOUSE). -kit-mouse on keeps them.
        static bool Skipped(string[] args, string step)
        {
            return KitFlags.Vita && step == "PreUpdate.SendMouseEvents" && KitFlags.Value(args, "-kit-mouse") != "on";
        }
#endif

        // Other modules' steps, each run just before the named step of the player loop (Hook, before Install).
        static readonly List<KeyValuePair<string, PlayerLoopSystem.UpdateFunction>> hooks = new List<KeyValuePair<string, PlayerLoopSystem.UpdateFunction>>();

        internal static void Hook(string step, PlayerLoopSystem.UpdateFunction run)
        {
            hooks.Add(new KeyValuePair<string, PlayerLoopSystem.UpdateFunction>(step, run));
        }

        internal static void Install(string[] args)
        {
            bool timing = KitFlags.Has(args, "-kit-phases");
#if VITAKIT_PHASES_SKIP_MOUSE
            if (!timing && !KitFlags.Vita && hooks.Count == 0) return;
#else
            if (!timing && hooks.Count == 0) return;
#endif
            PlayerLoopSystem loop = PlayerLoops.Current;
            PlayerLoopSystem[] top = loop.subSystemList;
            for (int t = 0; t < top.Length; t++)
            {
                string topName = top[t].type == null ? "?" : top[t].type.Name;
                PlayerLoopSystem[] steps = top[t].subSystemList ?? new PlayerLoopSystem[0];
                var timed = new List<PlayerLoopSystem>();
                foreach (PlayerLoopSystem step in steps)
                {
                    string name = topName + "." + (step.type == null ? "?" : step.type.Name);
#if VITAKIT_PHASES_SKIP_MOUSE
                    if (Skipped(args, name))
                    {
                        UnityEngine.Debug.Log("KIT_PHASES left out of the player loop: " + name);
                        continue;
                    }
#endif
                    foreach (KeyValuePair<string, PlayerLoopSystem.UpdateFunction> hook in hooks)
                        if (hook.Key == name) timed.Add(new PlayerLoopSystem { type = typeof(Phases), updateDelegate = hook.Value });
                    if (timing) timed.Add(Marker(name));
                    timed.Add(step);
                }
                if (timing) timed.Add(Marker(t == top.Length - 1 ? "(between frames)" : topName + " (end)"));
                top[t].subSystemList = timed.ToArray();
            }
            loop.subSystemList = top;
            sums = timing ? new long[names.Count] : null;
            PlayerLoops.Set(loop);
            if (timing) UnityEngine.Debug.Log("KIT_PHASES timing " + names.Count + " steps of the player loop");
        }

        static PlayerLoopSystem Marker(string name)
        {
            int index = names.Count;
            names.Add(name);
            return new PlayerLoopSystem { type = typeof(Phases), updateDelegate = () => Mark(index) };
        }

        static void Mark(int next)
        {
            long now = clock.ElapsedTicks;
            if (current >= 0) sums[current] += now - last;
            current = next;
            last = clock.ElapsedTicks;  // the marker's own time left out
        }

        // The steps that took 0.1 ms a frame or more, the most first, since the last report; null without -kit-phases.
        internal static string Report(int frames)
        {
            if (sums == null || frames <= 0) return null;
            double total = sums.Sum() * MsPerTick / frames;
            var line = new StringBuilder("KIT_PHASES ms/frame total=").Append(total.ToString("F2", Inv));
            foreach (int i in Enumerable.Range(0, sums.Length).OrderByDescending(i => sums[i]))
            {
                double ms = sums[i] * MsPerTick / frames;
                if (ms < 0.1) break;
                line.Append(' ').Append(names[i].Replace(' ', '_')).Append('=').Append(ms.ToString("F2", Inv));
            }
            for (int i = 0; i < sums.Length; i++) sums[i] = 0;
            return line.ToString();
        }
    }
}
