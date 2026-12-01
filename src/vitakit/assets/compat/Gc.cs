using System;
using Stopwatch = System.Diagnostics.Stopwatch;
using System.Globalization;
using System.Runtime.InteropServices;
using UnityEngine;
using UnityEngine.SceneManagement;

// When the garbage collector runs. IL2CPP's collector (Boehm's) stops the game and goes through the whole managed
// heap, which takes the PS Vita 0.15-0.2 s for 20 MB or so. It runs after a MB or two of allocations: in play, a stop
// every minute or so. On the PS Vita it is held (GC_disable) and collects only where a stop doesn't show, at the
// game's safe points: LevelStart (a level's start or restart, behind the load or the fade, with LevelMinMB or more)
// and Paused (the pause menu opening, with PauseMinMB or more), which the rewriter (rewriter/Patches.cs,
// PatchGcSafePoints) has the game's own methods call first. Play with no safe point collects where it is at CapMB of
// garbage. A port may also call CleanScene (a full collection, held or not).
//   -kit-gc game|held   game: the collector's own timing (other players' default); held: the PS Vita's default
//   -kit-gc-cap <MB>    with held, the garbage that collects anywhere (default CapMB)
// Each collection while held logs a KIT_GC line with its time.
// Also, for a port that calls them: Tune (Boehm's free space divisor, at startup) and CollectAtSceneChanges (a full
// collection at each scene unload and load), PS Vita only, and HeapMB (the managed heap's size).
// Compile-time switches:
//   VITAKIT_GC_SMALL_CAP     CapMB 8 instead of 24 (games that allocate a lot in their menus with little memory free)
//   VITAKIT_GC_HOLD_OPT_IN   held only with -kit-gc held, on the PS Vita too (for games without the safe points)
// A port's partial Gc can add a check of its own to each frame's cap check (PortCheckCap).
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static partial class Gc
    {
#if VITAKIT_GC_SMALL_CAP
        const float CapMB = 8f, LevelMinMB = 2f, PauseMinMB = 4f;
#else
        const float CapMB = 24f, LevelMinMB = 2f, PauseMinMB = 4f;
#endif
        const long MB = 1024 * 1024;
        static bool held;
        static long cap;

        // Boehm's own calls, linked into the PS Vita's code module (il2CppAssemblies.suprx) with the collector.
        [DllImport("__Internal")] static extern void GC_disable();
        [DllImport("__Internal")] static extern void GC_enable();
        [DllImport("__Internal")] static extern UIntPtr GC_get_bytes_since_gc();
        [DllImport("__Internal")] static extern UIntPtr GC_get_total_bytes();
        [DllImport("__Internal")] static extern void GC_set_free_space_divisor(UIntPtr value);
        [DllImport("__Internal")] static extern UIntPtr GC_get_heap_size();

        // The heap's growth on the PS Vita. Boehm's collector grows the heap instead of collecting once the bytes
        // allocated since the last collection pass heap size / free space divisor (3, IL2CPP's default), and the heap
        // never shrinks there: a menu's load can leave it at its peak with little main memory free, and the next load
        // then runs out growing it (GC_expand_hp_inner, psp2_get_mem). A larger divisor collects more often and grows less.
        //   -kit-gc-divisor <n>   the divisor (PS Vita default 8; 3 is Boehm's own)
        const int VitaDivisor = 8;

        // At startup, from a port that wants it (before the first big scene loads).
        internal static void Tune()
        {
            if (!KitFlags.Vita) return;
            int divisor = (int)KitFlags.Number(ProbeFiles.Args, "-kit-gc-divisor", VitaDivisor);
            GC_set_free_space_divisor((UIntPtr)Math.Max(1, divisor));
            Debug.Log("KIT_GC free space divisor " + divisor + ", heap " + HeapMB() + " MB");
        }

        // A full collection when a scene unloads and when one has loaded, PS Vita only: a load's garbage and the old
        // scene's objects are freed for the next allocations instead of the heap growing for them. Behind the load,
        // where its 0.2-0.5 s doesn't show. KIT_GC lines.
        //   -kit-gc-no-scene   none
        internal static void CollectAtSceneChanges()
        {
            if (!KitFlags.Vita || KitFlags.Has(ProbeFiles.Args, "-kit-gc-no-scene")) return;
            SceneManager.sceneUnloaded += scene => SceneCollect("unloaded " + scene.name);
            SceneManager.sceneLoaded += (scene, mode) => SceneCollect("loaded " + scene.name);
        }

        static void SceneCollect(string where)
        {
            double before = HeapMB();
            var watch = Stopwatch.StartNew();
            long live = GC.GetTotalMemory(true);
            Debug.Log("KIT_GC " + where + ": " + watch.Elapsed.TotalMilliseconds.ToString("F0", CultureInfo.InvariantCulture) + " ms, live " +
                      Mb(live) + " MB, heap " + before.ToString("F1", CultureInfo.InvariantCulture) + " -> " + HeapMB().ToString("F1", CultureInfo.InvariantCulture) + " MB");
        }

        // The managed heap's size (what the collector has taken from the system), in MB; -1 elsewhere.
        internal static double HeapMB()
        {
            return KitFlags.Vita ? Math.Round((long)GC_get_heap_size() / (double)MB, 1) : -1;
        }

        internal static void Install(string[] args)
        {
#if VITAKIT_GC_HOLD_OPT_IN
            if (!KitFlags.Vita || KitFlags.Value(args, "-kit-gc") != "held") return;
#else
            if (!KitFlags.Vita || KitFlags.Value(args, "-kit-gc", "held") != "held") return;
#endif
            cap = (long)(KitFlags.Number(args, "-kit-gc-cap", CapMB) * MB);
            GC_disable();
            held = true;
            Application.onBeforeRender += CheckCap;
#if VITAKIT_GC_HOLD_OPT_IN
            Debug.Log("KIT_GC held: collects at " + cap / MB + " MB of garbage");
#else
            Debug.Log("KIT_GC held: collects at level starts, pauses and " + cap / MB + " MB of garbage");
#endif
        }

        // Bytes allocated since the player started (the PS Vita's; elsewhere the heap's size, which a
        // collection takes down), for Prof's allocation mode.
        internal static long Allocated()
        {
            return KitFlags.Vita ? (long)GC_get_total_bytes() : GC.GetTotalMemory(false);
        }

        // A safe point: a level's start, or its restart from a checkpoint.
        public static void LevelStart()
        {
            if (held) Collect("level", (long)(LevelMinMB * MB));
        }

        // A safe point: the player paused (or the pause menu opened on its own).
        public static void Paused()
        {
            if (held) Collect("pause", (long)(PauseMinMB * MB));
        }

        // A full collection, even while the collector is held (KIT_GC scenes-clean then).
        internal static void CleanScene()
        {
            if (held) Collect("scenes-clean", 0);
            else GC.Collect();
        }

        static void CheckCap()
        {
            Collect("cap", cap);
            PortCheckCap();
        }

        // A port's own check, each frame while the collector is held, after the cap's (Collect what it wants).
        static partial void PortCheckCap();

        static void Collect(string where, long least)
        {
            long garbage = (long)GC_get_bytes_since_gc();
            if (garbage < least) return;
            long before = GC.GetTotalMemory(false);
            var watch = Stopwatch.StartNew();
            GC_enable();
            try { GC.Collect(); }
            finally { GC_disable(); }
            Debug.Log("KIT_GC " + where + ": " + watch.Elapsed.TotalMilliseconds.ToString("F0", CultureInfo.InvariantCulture) + " ms, " +
                      garbage / 1024 + " KB allocated since the last, heap " + Mb(before) + " -> " + Mb(GC.GetTotalMemory(false)) + " MB");
        }

        static string Mb(long bytes)
        {
            return (bytes / (double)MB).ToString("F1", CultureInfo.InvariantCulture);
        }
    }
}
