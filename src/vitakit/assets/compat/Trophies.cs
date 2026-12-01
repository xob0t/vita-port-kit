using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Runtime.CompilerServices;
using System.Runtime.InteropServices;
using System.Threading;
using UnityEngine;

// PS Vita trophies through the KitTrophy native plugin (Media/Plugins/KitTrophy.suprx, native/trophy).
// Unity 2018.2's PSP2 player has no trophy API, so the port's rewriter redirects the game's achievement calls to
// KitCompat.Trophies.Unlock(key) (or UnlockId(id)). Installed from Diag's PortModules after PowerWatch:
//   Guard("Trophies", Trophies.Install);
// On non-PS Vita platforms every entry point is a no-op (native calls sit in NoInlining helpers so Mono on Windows
// never probes for KitTrophy).
//   -kit-trophies on|off   enable or disable PS Vita trophy init and unlocks (default on on PS Vita)
// Runtime flow on PS Vita:
//   1. Reads app0:/Media/Plugins/trophies.tsv (line 1: "np_comm_id\t<ID>", then "<id>\t<key>").
//   2. Calls KitTrophyInit(commId) and polls KitTrophyPollSetup() once per frame in a lightweight MonoBehaviour
//      while Unity's player drives sceCommonDialogUpdate.
//   3. Once setup finishes, destroys the polling GameObject and starts one background thread that seeds a 128-bit
//      unlocked cache from KitTrophyUnlockedMask and drains queued unlocks through KitTrophyUnlock, pausing while
//      PowerWatch.Hold is active (app paused, unfocused, or in the post-resume settle window).
//   4. Any failure (such as 0x8055160c / 0x80551617 on retail firmware without NoTrpDrm) logs once and disables
//      trophies for the rest of the session so gameplay carries on unaffected.
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class Trophies
    {
        const int MaxTrophies = 128;
        const int ErrorCommSignVerify = unchecked((int)0x8055160C);
        const int ErrorTrpVerify = unchecked((int)0x80551617);
        const int ErrorPlatinumCannotUnlock = unchecked((int)0x80551610);
        const string MapPath = "app0:/Media/Plugins/trophies.tsv";

        static readonly object gate = new object();
        static readonly uint[] unlockedMask = new uint[4];
        static readonly uint[] queuedMask = new uint[4];
        static readonly uint[] ignoredMask = new uint[4];
        static readonly Queue<int> queue = new Queue<int>();
        static readonly List<string> pendingKeys = new List<string>();
        static readonly HashSet<string> pendingKeySet = new HashSet<string>(StringComparer.Ordinal);
        static readonly AutoResetEvent wake = new AutoResetEvent(false);
        static readonly HashSet<string> unknownKeys = new HashSet<string>(StringComparer.Ordinal);

        static volatile Dictionary<string, int> keyToId;
        static string[] idToKey;
        static string commId;
        static bool installed;
        static bool nativeStarted;
        static volatile bool disabled;
        static volatile bool stopping;
        static Thread worker;

        [DllImport("KitTrophy")]
        static extern int KitTrophyInit([MarshalAs(UnmanagedType.LPStr)] string id);

        [DllImport("KitTrophy")]
        static extern int KitTrophyPollSetup();

        [DllImport("KitTrophy")]
        static extern int KitTrophyUnlockedMask([Out] uint[] mask4);

        [DllImport("KitTrophy")]
        static extern int KitTrophyUnlock(int id);

        [DllImport("KitTrophy")]
        static extern int KitTrophyTerm();

        sealed class Runner : MonoBehaviour
        {
            void Update()
            {
                if (disabled || stopping)
                {
                    Destroy(gameObject);
                    return;
                }
                int status;
                try
                {
                    status = PollSetupNative();
                }
                catch (Exception e)
                {
                    Disable("poll failed (" + e.GetType().Name + ": " + e.Message + ")");
                    Destroy(gameObject);
                    return;
                }
                if (status > 0) return;
                Destroy(gameObject);
                if (status < 0)
                {
                    nativeStarted = false;
                    Disable("setup failed: 0x" + status.ToString("X8") + ErrorHint(status));
                    return;
                }
                StartWorker();
            }
        }

        // From Diag's PortModules (a RuntimeInitializeOnLoadMethod: the build lists those, so quickcode can't add one).
        internal static void Install()
        {
            if (Application.platform != RuntimePlatform.PSP2 || installed) return;
            installed = true;
            Start();
        }

        // Public API: unlock a trophy by its game achievement key (from port.toml [[trophies.items]]).
        public static void Unlock(string key)
        {
            if (Application.platform != RuntimePlatform.PSP2 || disabled || string.IsNullOrEmpty(key)) return;
            Dictionary<string, int> map = keyToId;
            if (map == null)
            {
                lock (gate)
                {
                    if (disabled) return;
                    map = keyToId;
                    if (map == null)
                    {
                        if (pendingKeySet.Add(key)) pendingKeys.Add(key);
                        return;
                    }
                }
            }
            UnlockMapped(map, key);
        }

        static void UnlockMapped(Dictionary<string, int> map, string key)
        {
            int id;
            if (!map.TryGetValue(key, out id))
            {
                bool first;
                lock (gate) first = unknownKeys.Add(key);
                if (first) Debug.Log("KIT_TROPHY unknown achievement key: " + key);
                return;
            }
            UnlockId(id);
        }

        // Public API: unlock a trophy directly by its PS Vita trophy ID (0..127).
        public static void UnlockId(int id)
        {
            if (Application.platform != RuntimePlatform.PSP2 || disabled) return;
            if (id < 0 || id >= MaxTrophies)
            {
                Debug.Log("KIT_TROPHY invalid trophy id: " + id);
                return;
            }
            lock (gate)
            {
                if (disabled || IsBitSet(unlockedMask, id) || IsBitSet(queuedMask, id) || IsBitSet(ignoredMask, id)) return;
                SetBit(queuedMask, id);
                queue.Enqueue(id);
                wake.Set();
            }
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static void Start()
        {
            if (!KitFlags.On(ProbeFiles.Args, "-kit-trophies"))
            {
                Disable("-kit-trophies off");
                return;
            }
            if (!LoadMap()) return;
            int ret;
            try
            {
                ret = InitNative(commId);
            }
            catch (Exception e)
            {
                Disable("no KitTrophy plugin (" + e.GetType().Name + ": " + e.Message + ")");
                return;
            }
            if (ret < 0)
            {
                Disable("init failed: 0x" + ret.ToString("X8") + ErrorHint(ret));
                return;
            }
            nativeStarted = true;
            Application.quitting += OnQuitting;
            var host = new GameObject("KitTrophies");
            host.hideFlags = HideFlags.HideAndDontSave;
            UnityEngine.Object.DontDestroyOnLoad(host);
            host.AddComponent<Runner>();
            Debug.Log("KIT_TROPHY setup started (" + commId + ", " + keyToId.Count + " mapped)");
        }

        static bool LoadMap()
        {
            if (!File.Exists(MapPath))
            {
                Disable("no map at " + MapPath);
                return false;
            }
            string[] lines;
            try
            {
                lines = File.ReadAllLines(MapPath);
            }
            catch (Exception e)
            {
                Disable("could not read " + MapPath + " (" + e.GetType().Name + ": " + e.Message + ")");
                return false;
            }
            return LoadMapLines(lines, MapPath);
        }

        internal static bool LoadMapLines(IEnumerable<string> lines, string source)
        {
            var map = new Dictionary<string, int>(StringComparer.Ordinal);
            var reverse = new string[MaxTrophies];
            string foundCommId = null;
            foreach (string raw in lines)
            {
                string line = raw.TrimEnd('\r', '\n');
                if (line.Length == 0 || line[0] == '#') continue;
                int tab = line.IndexOf('\t');
                if (tab <= 0) continue;
                string left = line.Substring(0, tab);
                string right = line.Substring(tab + 1);
                if (left == "np_comm_id")
                {
                    foundCommId = right.Trim();
                    continue;
                }
                int id;
                if (!int.TryParse(left, NumberStyles.Integer, CultureInfo.InvariantCulture, out id) ||
                    id < 0 || id >= MaxTrophies || right.Length == 0)
                    continue;
                map[right] = id;
                reverse[id] = right;
            }
            if (string.IsNullOrEmpty(foundCommId))
            {
                Disable(source + " has no np_comm_id");
                return false;
            }
            string[] buffered = null;
            lock (gate)
            {
                if (disabled) return false;
                commId = foundCommId;
                keyToId = map;
                idToKey = reverse;
                if (pendingKeys.Count > 0)
                {
                    buffered = pendingKeys.ToArray();
                    pendingKeys.Clear();
                    pendingKeySet.Clear();
                }
            }
            if (buffered != null)
            {
                for (int i = 0; i < buffered.Length; i++)
                    UnlockMapped(map, buffered[i]);
            }
            return true;
        }

        static void StartWorker()
        {
            lock (gate)
            {
                if (disabled || stopping || worker != null) return;
                worker = new Thread(Drain) { IsBackground = true, Name = "KitTrophies" };
                worker.Start();
            }
        }

        static void Drain()
        {
            if (!WaitWhileHeld()) return;
            var initial = new uint[4];
            int ret;
            try
            {
                ret = UnlockedMaskNative(initial);
            }
            catch (Exception e)
            {
                Disable("mask read failed (" + e.GetType().Name + ": " + e.Message + ")");
                return;
            }
            if (ret < 0)
            {
                Disable("mask read failed: 0x" + ret.ToString("X8") + ErrorHint(ret));
                return;
            }
            int seeded = 0;
            lock (gate)
            {
                for (int i = 0; i < 4; i++) unlockedMask[i] |= initial[i];
                for (int id = 0; id < MaxTrophies; id++)
                    if (IsBitSet(unlockedMask, id)) seeded++;
            }
            Debug.Log("KIT_TROPHY ready (" + commId + ", " + seeded + " already unlocked)");

            while (!stopping && !disabled)
            {
                if (!WaitWhileHeld()) return;
                int next = -1;
                lock (gate)
                {
                    while (queue.Count > 0)
                    {
                        int candidate = queue.Dequeue();
                        if (!IsBitSet(unlockedMask, candidate) && !IsBitSet(ignoredMask, candidate))
                        {
                            next = candidate;
                            break;
                        }
                        ClearBit(queuedMask, candidate);
                    }
                }
                if (next < 0)
                {
                    wake.WaitOne(500);
                    continue;
                }
                if (!WaitWhileHeld()) return;
                try
                {
                    ret = UnlockNative(next);
                }
                catch (Exception e)
                {
                    lock (gate) ClearBit(queuedMask, next);
                    Disable("unlock #" + next + " failed (" + e.GetType().Name + ": " + e.Message + ")");
                    return;
                }
                if (!ApplyUnlockResult(next, ret)) return;
            }
        }

        internal static bool ApplyUnlockResult(int id, int ret)
        {
            if (ret == 0)
            {
                lock (gate)
                {
                    SetBit(unlockedMask, id);
                    ClearBit(queuedMask, id);
                }
                string label = idToKey != null && idToKey[id] != null ? " (" + idToKey[id] + ")" : "";
                Debug.Log("KIT_TROPHY unlocked #" + id.ToString("D3", CultureInfo.InvariantCulture) + label);
                return true;
            }
            if (ret == ErrorPlatinumCannotUnlock)
            {
                bool first;
                lock (gate)
                {
                    first = !IsBitSet(ignoredMask, id);
                    SetBit(ignoredMask, id);
                    ClearBit(queuedMask, id);
                }
                if (first)
                    Debug.Log("KIT_TROPHY #" + id.ToString("D3", CultureInfo.InvariantCulture) + " is platinum (unlocked automatically)");
                return true;
            }
            lock (gate) ClearBit(queuedMask, id);
            Disable("unlock #" + id + " failed: 0x" + ret.ToString("X8") + ErrorHint(ret));
            return false;
        }

        static bool WaitWhileHeld()
        {
            while (!stopping && !disabled && PowerWatch.Hold)
                Thread.Sleep(250);
            return !stopping && !disabled;
        }

        static void Disable(string reason)
        {
            bool first;
            lock (gate)
            {
                first = !disabled;
                disabled = true;
                pendingKeys.Clear();
                pendingKeySet.Clear();
                queue.Clear();
                Array.Clear(queuedMask, 0, queuedMask.Length);
                wake.Set();
            }
            if (first) Debug.Log("KIT_TROPHY disabled: " + reason);
        }

        static void OnQuitting()
        {
            stopping = true;
            wake.Set();
            Thread t;
            lock (gate) t = worker;
            if (t != null)
            {
                try { t.Join(1000); }
                catch (Exception) { }
                if (t.IsAlive) return;
            }
            if (!nativeStarted) return;
            nativeStarted = false;
            try { TermNative(); }
            catch (Exception) { }
        }

        static string ErrorHint(int code)
        {
            if (code == ErrorCommSignVerify || code == ErrorTrpVerify)
                return " (install NoTrpDrm under *main for retail firmware)";
            return "";
        }

        static bool IsBitSet(uint[] mask, int id)
        {
            return (mask[id >> 5] & (1u << (id & 31))) != 0;
        }

        static void SetBit(uint[] mask, int id)
        {
            mask[id >> 5] |= 1u << (id & 31);
        }

        static void ClearBit(uint[] mask, int id)
        {
            mask[id >> 5] &= ~(1u << (id & 31));
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static int InitNative(string id)
        {
            return KitTrophyInit(id);
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static int PollSetupNative()
        {
            return KitTrophyPollSetup();
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static int UnlockedMaskNative(uint[] mask4)
        {
            return KitTrophyUnlockedMask(mask4);
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static int UnlockNative(int id)
        {
            return KitTrophyUnlock(id);
        }

        [MethodImpl(MethodImplOptions.NoInlining)]
        static int TermNative()
        {
            return KitTrophyTerm();
        }
    }
}
