using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.Linq;
using System.Text;

// Where a frame's time goes in the game's own code: in a build made with KIT_PROF=1 (a code-stage build
// switch; quickcode takes it), the rewriter (rewriter/Patches.cs, ProfileFrameMethods) times the game's frame
// methods (Update, LateUpdate, FixedUpdate and the like) between Enter and Exit. Times include the calls inside:
// the tree's top shows the game's whole frame, the levels below what it is spent on. Each heartbeat
// (-kit-heartbeat) logs the methods that took the most, per frame, and resets (KIT_PROF lines); the heartbeat's
// own ms= is the whole frame, so what the game's code doesn't take is the engine's (rendering, transforms and
// batching) and the wait for vsync.
//   -kit-prof alloc      bytes allocated instead of time: KB per frame, for what the garbage collector has to
//                         collect (compat/Gc.cs; the PS Vita's count goes up a few KB at a time, so a method's share
//                         shows over many frames)
//   -kit-prof-top <n>    the methods a KIT_PROF line lists (default 14)
//   -kit-prof-long <ms>  a frame of ms or more (default 500; 0 none) logs a KIT_PROF_LONG line: the methods' totals
//                         in that frame alone, with the collections and the KB allocated in it, for one-frame loads that
//                         a heartbeat's average per frame hides (Frame, from Diag's Update)
// A port's own exits (a partial Prof of its own) can count a share of a method apart, as "<name> far" (Add): those
// entries go on a KIT_PROF_FAR line of their own.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static partial class Prof
    {
        sealed class Entry
        {
            internal long sum;
            internal int calls;
            internal long window;  // since Diag's last Update: the frame -kit-prof-long reports
            internal int windowCalls;
        }

        static readonly Dictionary<string, Entry> entries = new Dictionary<string, Entry>();
        static readonly double MsPerTick = 1000.0 / Stopwatch.Frequency;
        static readonly CultureInfo Inv = CultureInfo.InvariantCulture;
        static readonly bool Alloc = KitFlags.Value(ProbeFiles.Args, "-kit-prof") == "alloc";

        // True once an instrumented method has run: the build has the profiler in.
        internal static bool Active { get { return entries.Count > 0; } }

        public static long Enter()
        {
            return Alloc ? Gc.Allocated() : Stopwatch.GetTimestamp();
        }

        public static void Exit(string name, long start)
        {
            Add(name, Enter() - start);
        }

        static void Add(string name, long spent)
        {
            Entry entry;
            if (!entries.TryGetValue(name, out entry)) entries[name] = entry = new Entry();
            entry.sum += spent;
            entry.calls++;
            entry.window += spent;
            entry.windowCalls++;
        }

        static readonly float LongMs = KitFlags.Number(ProbeFiles.Args, "-kit-prof-long", 500f);
        static int windowCollections = -1;
        static long windowAllocated;

        // From Diag's Update, once a frame, with the time since its last Update: a long frame's totals
        // (KIT_PROF_LONG <ms> ms frame, <n> collections, <KB> KB allocated: Type.Method ms (calls), ...), then a new window.
        internal static void Frame(float deltaMs)
        {
            if (!Active) return;
            int collections = System.GC.CollectionCount(0);
            long allocatedNow = Gc.Allocated();
            if (LongMs > 0f && deltaMs >= LongMs && windowCollections >= 0)
            {
                var line = new StringBuilder("KIT_PROF_LONG " + deltaMs.ToString("F0", Inv) + " ms frame, " +
                                             (collections - windowCollections) + " collections, " +
                                             ((allocatedNow - windowAllocated) / 1024) + " KB allocated:");
                foreach (KeyValuePair<string, Entry> pair in entries.Where(p => p.Value.windowCalls > 0).OrderByDescending(p => p.Value.window).Take(Math.Max(Top, 40)))
                {
                    double value = pair.Value.window * (Alloc ? 1 / 1024.0 : MsPerTick);
                    if (!Alloc && value < 1.0) break;
                    line.Append(' ').Append(pair.Key).Append(' ').Append(value.ToString("F0", Inv)).Append(Alloc ? " KB (" : " ms (")
                        .Append(pair.Value.windowCalls).Append("),");
                }
                UnityEngine.Debug.Log(line.ToString().TrimEnd(','));
            }
            foreach (Entry entry in entries.Values)
            {
                entry.window = 0;
                entry.windowCalls = 0;
            }
            windowCollections = collections;
            windowAllocated = allocatedNow;
        }

        // "KIT_PROF <frames> frames, <calls> calls a frame to <methods> methods: Type.Update 9.81 ms (1), ..." for the
        // top methods by time per frame since the last report (KB per frame with -kit-prof alloc), then starts again.
        static readonly int Top = KitFlags.Int(ProbeFiles.Args, "-kit-prof-top", 14);

        internal static string Report(int frames)
        {
            return Report(frames, Top);
        }

        internal static string Report(int frames, int top)
        {
            if (frames <= 0 || entries.Count == 0) return null;
            long calls = 0;
            int methods = 0;
            foreach (KeyValuePair<string, Entry> pair in entries)
                if (pair.Value.calls > 0 && !pair.Key.EndsWith(" far"))
                {
                    calls += pair.Value.calls;
                    methods++;
                }
            var line = new StringBuilder("KIT_PROF " + frames + " frames, " + (calls / frames) + " calls a frame to " + methods + " methods:");
            Append(line, entries.Where(p => !p.Key.EndsWith(" far")), top, frames);
            string result = line.ToString().TrimEnd(',');
            // The shares counted apart ("<name> far") on a line of their own: KIT_PROF_FAR <frames> frames: <name> far ms (calls), ...
            if (entries.Any(p => p.Key.EndsWith(" far") && p.Value.sum > 0))
            {
                var far = new StringBuilder("KIT_PROF_FAR " + frames + " frames:");
                Append(far, entries.Where(p => p.Key.EndsWith(" far")), top, frames);
                result += "\n" + far.ToString().TrimEnd(',');
            }
            foreach (Entry entry in entries.Values)
            {
                entry.sum = 0;
                entry.calls = 0;
            }
            return result;
        }

        static void Append(StringBuilder line, IEnumerable<KeyValuePair<string, Entry>> list, int top, int frames)
        {
            foreach (KeyValuePair<string, Entry> pair in list.OrderByDescending(p => p.Value.sum).Take(top))
            {
                if (pair.Value.sum == 0) break;
                line.Append(' ').Append(pair.Key).Append(' ')
                    .Append((pair.Value.sum * (Alloc ? 1 / 1024.0 : MsPerTick) / frames).ToString("F2", Inv)).Append(Alloc ? " KB (" : " ms (")
                    .Append(((double)pair.Value.calls / frames).ToString("F0", Inv)).Append("),");
            }
        }
    }
}
