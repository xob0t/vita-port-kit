using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Linq;
using System.Text;
using System.Threading;
using UnityEngine;
using Debug = UnityEngine.Debug;

// The probe's flags and the player's log on the PS Vita, where a player gets no command line and
// Unity's log goes only to a development kit's console. Flags come from the command line, and on
// the PS Vita also from ux0:data/kit/args.txt (vita.py args; with VITAKIT_ARGS_ONCE the launch that reads it renames it
// to args.used.txt, so the flags apply to that launch only); the player's log messages go to
// ux0:data/kit/log.txt (vita.py log; the two runs before in log.prev.txt and log.prev2.txt): errors and
// exceptions with their stack traces, a message repeated back to back as one line with its count, and nothing
// more once the file reaches MaxBytes, so an error every frame cannot fill the card. A thread of its own writes
// the lines so a slow memory-card flush does not stall the main thread. A write that takes 150 ms or more adds a
// KIT_LOG_SLOW line. -kit-log-sync writes on the logging thread, as before.
// The writer runs at the main thread's priority, on any CPU, and notes lines that waited a second or
// more (KIT_LOG_LATE); Flush writes what is queued (including lines kept after a failed write) from the calling
// thread, for the stall dump's crash.
// A write that fails (the card not back yet after a wake from sleep, say) is tried again with the file reopened,
// every RetryMs outside the locks for up to RetrySeconds, the lines kept in a shared batch; the first write that
// goes through is preceded by a KIT_LOG_ERROR line with the error and the wait. After RetrySeconds of continuous
// failure the log stops, and new lines are dropped rather than queued.
// -kit-alive <s>: every s seconds ux0:data/kit/alive.txt says whether the game or only its log's writer stopped.
// Direct puts a line in the log without Unity's logging, for code that runs while the main thread may hang.
// The flag helpers every module uses are in Helpers.cs. A port's part of the class (partial) gives the log's first
// line its game's name (PortTitle) and runs its own steps as the log opens (PortLogOpen) and at the end of Install
// on every player (PortInstalled).
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static partial class ProbeFiles
    {
        public const string Folder = "ux0:data/kit";
        const long MaxBytes = 8 << 20;

        static string[] args;
        static StreamWriter log;
        static string last;
        static int repeats;
        static long written;
        static readonly object gate = new object();
        static readonly Queue<KeyValuePair<long, string>> pending = new Queue<KeyValuePair<long, string>>();  // (queued at, line)
        static readonly object fileGate = new object();  // held while lines are written
        static StreamWriter output;  // the threaded writer's file (fileGate); null while it needs opening again
        static bool closed;  // the threaded writer's file is full or given up (fileGate)
        static long failedAt;  // Stopwatch timestamp of the first failed write since the last good batch (fileGate)
        static string failure;  // what that write threw, null while writes work (fileGate)
        static bool failureNoted;  // KIT_LOG_ERROR written for the current failure episode (fileGate)
        // Lines taken off pending and not yet written (fileGate), so Flush also writes lines kept after a failure;
        // batchCount is its count, for the writer's wait.
        static readonly List<KeyValuePair<long, string>> batch = new List<KeyValuePair<long, string>>();
        static volatile int batchCount;
        const double RetrySeconds = 60.0;
        const int RetryMs = 250;
        enum Wrote { All, Failed, Closed }
        // For -kit-alive: lines queued and written, and since when (Stopwatch ticks) the writer has been in a write.
        static long queuedLines, writtenLines, writingSince;
        static string path;
        static bool sync;
        static int mainPriority;
        const double SlowMs = 150.0, LateMs = 1000.0;
        [System.Runtime.InteropServices.DllImport("KitClock")] static extern int KitThreadSelf();
        [System.Runtime.InteropServices.DllImport("KitClock")] static extern int KitThreadQuery(int uid, int[] info, byte[] name);
        [System.Runtime.InteropServices.DllImport("KitClock")] static extern int KitThreadSet(int uid, int priority, int affinity);

        static bool Vita { get { return Application.platform == RuntimePlatform.PSP2; } }

        // The command line, and on the PS Vita the words of args.txt after it ("quoted words" kept whole).
        public static string[] Args
        {
            get
            {
                if (args != null) return args;
                string[] line = Environment.GetCommandLineArgs();
                string file = Vita ? Path.Combine(Folder, "args.txt") : null;
                if (file == null || !File.Exists(file)) return args = line;
                string text = File.ReadAllText(file);
#if VITAKIT_ARGS_ONCE
                // One launch's: the file becomes args.used.txt once read, so the next launch (the user's own, from the
                // LiveArea) gets no test flags; -kit-mute left in it once silenced the user's game.
                try
                {
                    string used = Path.Combine(Folder, "args.used.txt");
                    if (File.Exists(used)) File.Delete(used);
                    File.Move(file, used);
                }
                catch (Exception exception)
                {
                    Debug.LogWarning("KitCompat: args.txt stays: " + exception.Message);
                }
#endif
                var words = System.Text.RegularExpressions.Regex.Matches(text, "\"([^\"]*)\"|(\\S+)").Cast<System.Text.RegularExpressions.Match>()
                    .Select(m => m.Groups[1].Success ? m.Groups[1].Value : m.Groups[2].Value);
                return args = line.Concat(words).ToArray();
            }
        }

        // The log's first line names the game: the port's title, else the product's name.
        static partial void PortTitle(ref string title);
        // In the PS Vita's Install, once the log is open and the culture logged.
        static partial void PortLogOpen();
        // At the end of Install, on every player.
        static partial void PortInstalled();

        [RuntimeInitializeOnLoadMethod(RuntimeInitializeLoadType.BeforeSceneLoad)]
        static void Install()
        {
            string culture = Settings.Culture();  // before anything turns a number into text (Settings.cs)
            if (!Vita)
            {
                if (culture != null) Debug.Log(culture);
                PortInstalled();
                return;
            }
            try
            {
                Directory.CreateDirectory(Folder);
                KeepPrevious();
                path = Path.Combine(Folder, "log.txt");
                log = new StreamWriter(path, false, new UTF8Encoding(false));
                string title = null;
                PortTitle(ref title);
                log.WriteLine((title ?? Application.productName) + " " + Application.version + ", Unity " + Application.unityVersion + ", started " + Saves.Now().ToString("s"));
                log.WriteLine("args: " + string.Join(" ", Args.Skip(1).ToArray()));
                if (keepFailed != null) log.WriteLine("KIT_LOG the logs before weren't all kept: " + keepFailed);
                log.Flush();
                sync = KitFlags.Has(Args, "-kit-log-sync");
                if (!sync)
                {
                    mainPriority = MainPriority();
                    output = log;
                    new Thread(WriteLines) { IsBackground = true, Name = "KitLog" }.Start();
                }
                Application.logMessageReceivedThreaded += Write;
                float alive = KitFlags.Number(Args, "-kit-alive", -1f);
                if (alive > 0f) new Thread(() => KeepAlive(alive)) { IsBackground = true, Name = "KitAlive" }.Start();
                if (culture != null) Debug.Log(culture);
                PortLogOpen();
            }
            catch (Exception exception)
            {
                Debug.LogWarning("KitCompat: no log file in " + Folder + ": " + exception.Message);
            }
            PortInstalled();
        }

        // The last runs' logs: log.txt becomes log.prev.txt and that log.prev2.txt (vita.py log --prev
        // [2]), so the log of a run that crashed survives the next launch or two. A failure is noted in
        // the new log (keepFailed).
        static string keepFailed;

        static void KeepPrevious()
        {
            string[] names = { "log.txt", "log.prev.txt", "log.prev2.txt" };
            for (int i = names.Length - 1; i > 0; i--)
            {
                try
                {
                    string from = Path.Combine(Folder, names[i - 1]), to = Path.Combine(Folder, names[i]);
                    if (!File.Exists(from)) continue;
                    if (File.Exists(to)) File.Delete(to);
                    File.Move(from, to);
                }
                catch (Exception exception)
                {
                    keepFailed = names[i - 1] + " -> " + names[i] + ": " + exception.Message;
                }
            }
        }

        // A line straight into the log's queue, without Debug.Log and without any Unity call (a hung main thread may hold
        // a lock Unity's logging needs): a stall report, the stall dump's last line. Its time is realtimeSinceStartup as
        // of the last line logged the normal way, plus the time since. Only where the log file is (the PS Vita).
        internal static void Direct(string message)
        {
            Write(message, "", LogType.Log, true);
        }

        static float lastRealtime;
        static readonly Stopwatch sinceLast = Stopwatch.StartNew();

        static void Write(string message, string stack, LogType type)
        {
            Write(message, stack, type, false);
        }

        static void Write(string message, string stack, LogType type, bool direct)
        {
            lock (gate)
            {
                if (log == null) return;
                string entry = type == LogType.Log || type == LogType.Warning ? message : type + ": " + message + "\n" + stack;
                if (entry == last)
                {
                    repeats++;
                    return;
                }
                float now;
                if (direct) now = lastRealtime + (float)sinceLast.Elapsed.TotalSeconds;
                else
                {
                    now = lastRealtime = Time.realtimeSinceStartup;
                    sinceLast.Reset();
                    sinceLast.Start();
                }
                string line = (repeats > 0 ? "  (the line above " + repeats + " more times)\n" : "") +
                              now.ToString("F2") + " " + entry.TrimEnd();
                last = entry;
                repeats = 0;
                written += line.Length + 1;
                if (written > MaxBytes) line = null;  // the last: "(log full)"
                if (sync)
                {
                    Put(log, line);
                    if (line == null) log = null;
                    return;
                }
                if (line == null) log = null;
                pending.Enqueue(new KeyValuePair<long, string>(Stopwatch.GetTimestamp(), line));
                queuedLines++;
                Monitor.Pulse(gate);
            }
        }

        // The writer thread: takes the lines logged so far and writes them outside the lock, so a slow
        // card holds up only this thread. A failed write is tried again after RetryMs, holding no lock in between.
        static void WriteLines()
        {
            var first = new KeyValuePair<long, string>(Stopwatch.GetTimestamp(), "KIT_LOG writer " + Boost());
            lock (fileGate)
            {
                batch.Insert(0, first);
                batchCount = batch.Count;
            }
            while (true)
            {
                lock (gate)
                {
                    while (pending.Count == 0 && batchCount == 0) Monitor.Wait(gate);
                }
                Wrote result = WriteQueued(Timeout.Infinite);
                if (result == Wrote.Closed)
                {
                    // Full, or the card stayed unwritable: nothing more is queued (Write drops the lines).
                    lock (gate)
                    {
                        log = null;
                        pending.Clear();
                    }
                    return;
                }
                if (result == Wrote.Failed) Thread.Sleep(RetryMs);  // outside the locks; unwritten lines stay in batch
            }
        }

        // The queued lines (batch, then pending), written under fileGate (the file opened again first after a
        // failure): a KIT_LOG_ERROR line after failed writes, and a KIT_LOG_LATE line when the oldest waited
        // LateMs or more. The lines written are taken off batch. Failed when a write failed (or fileGate wasn't
        // had within ms), Closed once the log is full or has failed for RetrySeconds. Locks: fileGate, then gate.
        static Wrote WriteQueued(int ms)
        {
            if (!Monitor.TryEnter(fileGate, ms)) return Wrote.Failed;
            List<KeyValuePair<long, string>> lines = batch;
            int done = 0;
            try
            {
                if (closed) return Wrote.Closed;
                lock (gate)
                {
                    lines.AddRange(pending);
                    pending.Clear();
                }
                if (lines.Count == 0) return Wrote.All;
                if (output == null) output = new StreamWriter(path, true, new UTF8Encoding(false));
                if (failure != null && !failureNoted)
                {
                    double seconds = (Stopwatch.GetTimestamp() - failedAt) / (double)Stopwatch.Frequency;
                    output.WriteLine("KIT_LOG_ERROR " + failure + "; written again after " + seconds.ToString("F1") + " s");
                    output.Flush();
                    failureNoted = true;
                }
                double waited = (Stopwatch.GetTimestamp() - lines[0].Key) * 1000.0 / Stopwatch.Frequency;
                if (waited >= LateMs && !Put(output, "KIT_LOG_LATE " + lines.Count + " lines waited up to " + waited.ToString("F0") + " ms"))
                    return Close();
                for (; done < lines.Count; done++)
                {
                    Interlocked.Exchange(ref writingSince, Stopwatch.GetTimestamp());
                    bool open = Put(output, lines[done].Value);
                    Interlocked.Exchange(ref writingSince, 0);
                    if (!open)
                    {
                        done++;
                        return Close();
                    }
                    Interlocked.Increment(ref writtenLines);
                }
                failure = null;  // only once the queued lines are written: RetrySeconds counts from the first failure
                failureNoted = false;
                return Wrote.All;
            }
            catch (Exception e)
            {
                Interlocked.Exchange(ref writingSince, 0);
                try
                {
                    if (output != null) output.Dispose();
                }
                catch (Exception)
                {
                }
                output = null;
                if (failure == null)
                {
                    failure = e.GetType().Name + ": " + e.Message;
                    failedAt = Stopwatch.GetTimestamp();
                }
                else if ((Stopwatch.GetTimestamp() - failedAt) / (double)Stopwatch.Frequency >= RetrySeconds) return Close();
                return Wrote.Failed;
            }
            finally
            {
                if (closed) lines.Clear();  // nothing more is written: don't keep them
                else lines.RemoveRange(0, done);
                batchCount = lines.Count;
                // Lines left (Flush's write failed): wake the writer, which may have found the queue empty meanwhile.
                if (lines.Count > 0)
                    lock (gate)
                        Monitor.Pulse(gate);
                Monitor.Exit(fileGate);
            }
        }

        // The log stops for good (under fileGate).
        static Wrote Close()
        {
            closed = true;
            output = null;
            return Wrote.Closed;
        }

        // Writes what is queued from the calling thread, the lines the writer kept after a failed write included,
        // taking at most ms for a write in progress and for failed writes tried again (Diag's stall dump, before it
        // crashes the player). A write the card stalls on can't be cut short.
        public static void Flush(int ms)
        {
            if (sync || path == null) return;
            Stopwatch watch = Stopwatch.StartNew();
            while (true)
            {
                int left = ms < 0 ? Timeout.Infinite : ms - (int)watch.ElapsedMilliseconds;
                if (ms >= 0 && left <= 0) return;
                if (WriteQueued(left) != Wrote.Failed) return;
                Thread.Sleep(ms < 0 ? 200 : Math.Min(200, Math.Max(1, ms - (int)watch.ElapsedMilliseconds)));
            }
        }

        // The writer at the main thread's priority (64, the highest a user thread has; it starts at 159,
        // below every busy thread of a load), on any of the three user CPUs; what it was and is.
        static string Boost()
        {
            try
            {
                int self = KitThreadSelf();
                var info = new int[10];
                var name = new byte[32];
                KitThreadQuery(self, info, name);
                string was = "priority " + info[1] + " cpus 0x" + info[2].ToString("X");
                int result = KitThreadSet(self, mainPriority >= 64 ? mainPriority : 64, 0x70000 /* CPUs 0-2 */);
                KitThreadQuery(self, info, name);
                return "was " + was + "; main thread priority " + mainPriority + "; now priority " + info[1] + " cpus 0x" + info[2].ToString("X") +
                       (result < 0 ? " (set failed 0x" + result.ToString("X8") + ")" : "");
            }
            catch (Exception e)
            {
                return "not boosted: " + e.GetType().Name;
            }
        }

        // The calling (main) thread's priority, or 0.
        static int MainPriority()
        {
            try
            {
                var info = new int[10];
                return KitThreadQuery(KitThreadSelf(), info, new byte[32]) == 0 ? info[1] : 0;
            }
            catch (Exception)
            {
                return 0;
            }
        }

        // One line, written and flushed; null closes the file with "(log full)". False once closed.
        static bool Put(StreamWriter file, string line)
        {
            if (line == null)
            {
                file.WriteLine("(log full)");
                file.Dispose();
                return false;
            }
            long start = Stopwatch.GetTimestamp();
            file.WriteLine(line);
            file.Flush();
            double ms = (Stopwatch.GetTimestamp() - start) * 1000.0 / Stopwatch.Frequency;
            if (ms >= SlowMs)
            {
                // The line is written: a failure here mustn't have it written again (the next line meets the error).
                try
                {
                    file.WriteLine(Time.realtimeSinceStartup.ToString("F2") + " KIT_LOG_SLOW the card took " + ms.ToString("F0") + " ms to write a line" +
                                   (sync ? " (the logging thread waited)" : ""));
                    file.Flush();
                }
                catch (Exception)
                {
                }
            }
            return true;
        }

        // -kit-alive <s>: every s seconds a thread of its own rewrites ux0:data/kit/alive.txt with the time, the
        // main thread's last frame (Diag), and the log's lines queued and written and how long the writer has been in
        // its current write: when the log stops, whether the game stopped, or only the log's writer.
        static void KeepAlive(float every)
        {
            var clock = Stopwatch.StartNew();
            string file = Path.Combine(Folder, "alive.txt");
            while (true)
            {
                Thread.Sleep(Math.Max(100, (int)(every * 1000f)));
                long since = Interlocked.Read(ref writingSince);
                int waiting;
                lock (gate) waiting = pending.Count;
                string text = "t=" + clock.Elapsed.TotalSeconds.ToString("F1", CultureInfo.InvariantCulture) +
                              " frame=" + Diag.LastFrame + " frameAt=" + Diag.LastFrameAt.ToString("F2", CultureInfo.InvariantCulture) +
                              " queued=" + Interlocked.Read(ref queuedLines) + " written=" + Interlocked.Read(ref writtenLines) + " pending=" + waiting +
                              " writingMs=" + (since == 0 ? 0 : (long)((Stopwatch.GetTimestamp() - since) * 1000.0 / Stopwatch.Frequency)) + "\n";
                try
                {
                    File.WriteAllText(file, text);
                }
                catch (Exception)
                {
                }
            }
        }
    }

}
