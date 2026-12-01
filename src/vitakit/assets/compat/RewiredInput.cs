using System.Linq;
using UnityEngine;

// Which Unity joystick slots Rewired reads axes from. A game that ships Rewired's Windows plugin only has Rewired read
// its controllers on the PS Vita through Unity's Input: each frame, every axis of every joystick slot Unity reports
// (four on the PS Vita, the pad in one of them), each an Input.GetAxis by name ("Joy3Axis17") that Unity looks up
// among the project's axes (Rewired's 16 joysticks of 29 axes and the game's own): 1.7 ms of a frame measured in one
// port. The rewriter (its Rewired axes pass) starts Rewired's UnityInputHelper axis readers with Polled(joystick, axis):
// a slot whose name Unity reports empty reads 0 without a lookup, and so does an axis past the 8th: Rewired's PS Vita
// map (SonyPlaystationVita.asset) reads axes 1, 2, 4 and 5, the sticks, and 6 and 7, but Rewired reads all 29 of a pad
// to see whether any moves. The names are read again every 120 frames, so a pad that comes or goes (a PS TV's) is
// picked up as Rewired itself picks it up. Use with RewiredTrim.cs (its keyboard and mouse off).
// Trimmed (the same flag) also has Rewired skip Unity's mouse (ThreadSafeUnityInput.Mouse.Update) and its FixedUpdate
// where the game's configuration doesn't ask for it, and its button reads of empty slots.
//   -kit-rewired-axes all   read every slot, as the game does (the default off the PS Vita)
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class RewiredInput
    {
        static bool? everySlot;
        static string[] names;
        static int namesFrame;

        const int VitaAxes = 8;

        public static bool Trimmed()
        {
            if (everySlot == null) everySlot = !KitFlags.Vita || KitFlags.Value(ProbeFiles.Args, "-kit-rewired-axes") == "all";
            return !everySlot.Value;
        }

        public static bool Polled(int joystick, int axis)
        {
            if (!Trimmed()) return true;
            if (names == null || Time.frameCount - namesFrame >= 120)
            {
                string[] now = Input.GetJoystickNames();
                if (names == null || !now.SequenceEqual(names))
                    Debug.Log("KIT_REWIRED_INPUT joystick slots: " + string.Join(", ", now.Select((n, i) => (i + 1) + "=\"" + n + "\"").ToArray()));
                names = now;
                namesFrame = Time.frameCount;
            }
            return axis < VitaAxes && joystick >= 1 && joystick <= names.Length && !string.IsNullOrEmpty(names[joystick - 1]);
        }
    }
}
