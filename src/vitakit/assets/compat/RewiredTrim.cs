using System;
using System.Collections;
using System.Linq;
using System.Reflection;
using UnityEngine;

// Rewired's controllers on the PS Vita. A game that ships Rewired's Windows plugin only has Rewired read its
// controllers on the PS Vita through Unity's Input, polling a keyboard and a mouse besides the pad each frame (unless
// the game's configuration disables them for the PS Vita). Once Rewired is ready, the PS Vita disables its keyboard
// and mouse (Controller.enabled): 0.8 ms of each frame in one port. Diag's install calls Install (a port's hook).
//   -kit-rewired game   leave them on, as the game does (the default off the PS Vita)
//   -kit-rewired log    log Rewired's controllers and its components, once it is ready (KIT_REWIRED)
//   -kit-rewired trim   besides, disable its keyboard and mouse (the PS Vita's default, without the log)
//   -kit-rewired pad    besides, disable the joysticks without a hardware name (Unity's empty joystick slots)
// KitCompat doesn't reference Rewired: everything goes through reflection (link.xml keeps Rewired_Core whole).
// Part of KitCompat; see Compat2018.cs.
namespace KitCompat
{
    public static class RewiredTrim
    {
        static string mode;
        static Type reInput;

        internal static void Install(string[] args)
        {
            mode = KitFlags.Value(args, "-kit-rewired") ?? (KitFlags.Vita ? "default" : null);
            if (mode == null || mode == "game") return;
            Application.onBeforeRender += WhenReady;
        }

        static void WhenReady()
        {
            if (reInput == null)
                reInput = AppDomain.CurrentDomain.GetAssemblies().Select(a => a.GetType("Rewired.ReInput", false)).FirstOrDefault(t => t != null);
            if (reInput == null || !(bool)Get(null, reInput, "isReady")) return;
            Application.onBeforeRender -= WhenReady;
            try
            {
                Apply();
            }
            catch (Exception exception)
            {
                Debug.Log("KIT_REWIRED failed: " + exception);
            }
        }

        static void Apply()
        {
            object controllers = Get(null, reInput, "controllers");
            object keyboard = Get(controllers, null, "Keyboard");
            object mouse = Get(controllers, null, "Mouse");
            if (mode == "default")
            {
                Disable(keyboard, mouse);
                return;
            }
            Debug.Log("KIT_REWIRED keyboard " + Describe(keyboard) + ", mouse " + Describe(mouse) + ", joysticks " + Get(controllers, null, "joystickCount"));
            foreach (object joystick in (IEnumerable)Get(controllers, null, "Joysticks"))
                Debug.Log("KIT_REWIRED joystick " + Describe(joystick) + " (" + Get(joystick, null, "hardwareName") + ")");
            PropertyInfo all = controllers.GetType().GetProperty("Controllers");
            if (all != null)
                foreach (object controller in (IEnumerable)all.GetValue(controllers, null))
                    Debug.Log("KIT_REWIRED controller " + Get(controller, null, "type") + " id " + Get(controller, null, "id") + ": " + Describe(controller) +
                              " (" + Get(controller, null, "hardwareName") + ", " + controller.GetType().FullName + ")");
            object players = Get(null, reInput, "players");
            Debug.Log("KIT_REWIRED players " + Get(players, null, "allPlayerCount"));
            foreach (MonoBehaviour behaviour in UnityEngine.Object.FindObjectsOfType<MonoBehaviour>())
            {
                Type type = behaviour.GetType();
                if (type.Assembly.GetName().Name != "Rewired_Core") continue;
                Debug.Log("KIT_REWIRED component " + type.FullName + " (" + type.BaseType + ") on " + behaviour.gameObject.name);
            }
            if (mode != "trim" && mode != "pad") return;
            Disable(keyboard, mouse);
            Debug.Log("KIT_REWIRED keyboard and mouse disabled: " + Describe(keyboard) + ", " + Describe(mouse));
            if (mode != "pad") return;
            foreach (object joystick in ((IEnumerable)Get(controllers, null, "Joysticks")).Cast<object>().ToArray())
            {
                if (!string.IsNullOrEmpty((string)Get(joystick, null, "hardwareName"))) continue;
                joystick.GetType().GetProperty("enabled").SetValue(joystick, false, null);
                Debug.Log("KIT_REWIRED joystick without a name disabled: " + Describe(joystick));
            }
        }

        static void Disable(params object[] controllers)
        {
            foreach (object controller in controllers)
                if (controller != null) controller.GetType().GetProperty("enabled").SetValue(controller, false, null);
        }

        static string Describe(object controller)
        {
            return controller == null ? "none" : Get(controller, null, "name") + " enabled=" + Get(controller, null, "enabled");
        }

        static object Get(object target, Type type, string name)
        {
            type = type ?? target.GetType();
            const BindingFlags Public = BindingFlags.Public | BindingFlags.Instance | BindingFlags.Static;
            PropertyInfo property = type.GetProperty(name, Public);
            if (property != null) return property.GetValue(target, null);
            FieldInfo field = type.GetField(name, Public);
            if (field != null) return field.GetValue(target);
            throw new MissingMemberException(type.FullName, name);
        }
    }
}
