using System;
using System.Collections.Generic;
using System.Linq;
using Mono.Cecil;
using Mono.Cecil.Cil;

// Type layouts that the newer runtimes the game was built for accept and the target's Mono (2018)
// rejects with a TypeLoadException when it sets up the type's vtable. The editor and the IL2CPP
// build don't load the types, so only the player finds them, and only when it first uses one.
// Part of the assembly rewriter; see DowngradeAssemblies.cs.
partial class DowngradeAssemblies
{
    // A class that lists an interface its base class already implements, and implements none of the
    // interface's methods itself, gets its methods from the base class's implementations, explicit
    // ones (MethodImpl) included. Mono 2018 does not look at the base class's explicit
    // implementations then: "no implementation for interface method ... in class ..." (Rewired_Core,
    // whose obfuscated classes do this; Rewired failed to start, so the game had no input). The
    // class's own listing changes nothing then, so it goes. A class that implements any of the
    // interface's methods itself, explicitly or by a virtual method of the same name, keeps it.
    static int ReimplementedInterfaces(ModuleDefinition module)
    {
        int count = 0;
        foreach (TypeDefinition type in AllTypes(module.Types))
        {
            if (type.IsInterface || type.BaseType == null) continue;
            foreach (InterfaceImplementation listed in type.Interfaces.ToArray())
            {
                TypeDefinition contract = ResolveOrSkip(listed.InterfaceType, "ReimplementedInterfaces " + type.FullName);
                if (contract == null) continue;
                string name = listed.InterfaceType.FullName;
                bool own = type.Methods.Any(m => m.Overrides.Any(o => o.DeclaringType.FullName == name)) ||
                           contract.Methods.Any(im => type.Methods.Any(m => m.IsVirtual && m.Name == im.Name));
                if (!BaseImplements(type.BaseType, name)) continue;
                if (!own)
                {
                    type.Interfaces.Remove(listed);
                    count++;
                    continue;
                }
                count += ForwardExplicitImplementations(module, type, contract, listed.InterfaceType);
            }
        }
        return count;
    }

    // Default interface methods (C# 8), which 2018.2's IL2CPP can't build ("not implemented on non-abstract
    // class"): UniTask's IUniTaskSource<T> implements .NET's IValueTaskSource<T> (KitCompat's stand-in here) in
    // the interface itself, so that a UniTask converts to a ValueTask. Such a method goes, and so does the listing
    // of the interface it implements, on every type of the module that doesn't implement that interface's methods
    // itself: nothing converts a UniTask to a ValueTask in the game.
    static int DropDefaultInterfaceMethods(ModuleDefinition module)
    {
        var dropped = new HashSet<string>();
        int count = 0;
        foreach (TypeDefinition type in AllTypes(module.Types).Where(t => t.IsInterface))
            foreach (MethodDefinition method in type.Methods.Where(m => m.HasBody && !m.IsStatic && m.HasOverrides).ToArray())
            {
                foreach (MethodReference overridden in method.Overrides)
                {
                    TypeReference owner = overridden.DeclaringType;
                    while (owner is TypeSpecification) owner = ((TypeSpecification)owner).ElementType;
                    dropped.Add(owner.FullName);
                }
                type.Methods.Remove(method);
                count++;
            }
        // A default method that hides a base interface's (IUniTaskSource<T>'s "new GetStatus", which calls
        // IUniTaskSource's): it goes, and calls to it call the base interface's method.
        // By "Interface::Name/parameter count" (a removed method has no declaring type any more).
        var hidden = new Dictionary<string, MethodDefinition>();
        foreach (TypeDefinition type in AllTypes(module.Types).Where(t => t.IsInterface))
            foreach (MethodDefinition method in type.Methods.Where(m => m.HasBody && !m.IsStatic && !m.HasOverrides).ToArray())
            {
                MethodDefinition baseMethod = type.Interfaces
                    .Select(i => ResolveOrSkip(i.InterfaceType, "DropDefaultInterfaceMethods " + type.FullName))
                    .Where(i => i != null && !i.HasGenericParameters)
                    .SelectMany(i => i.Methods)
                    .FirstOrDefault(m => !m.IsStatic && !m.HasBody && SameSignature(m, method));
                if (baseMethod == null)
                {
                    problems.Add(module.Name + ": default interface method " + method.FullName + " hides no base interface method");
                    continue;
                }
                hidden[type.FullName + "::" + method.Name + "/" + method.Parameters.Count] = baseMethod;
                type.Methods.Remove(method);
                count++;
            }
        Func<MethodReference, MethodDefinition> hides = called =>
        {
            TypeReference owner = called.DeclaringType;
            while (owner is TypeSpecification) owner = ((TypeSpecification)owner).ElementType;
            MethodDefinition found;
            return hidden.TryGetValue(owner.FullName + "::" + called.Name + "/" + called.Parameters.Count, out found) ? found : null;
        };
        // Explicit implementations of a removed method implement nothing now.
        foreach (TypeDefinition type in AllTypes(module.Types))
            foreach (MethodDefinition method in type.Methods)
                foreach (MethodReference overridden in method.Overrides.ToArray())
                    if (hides(overridden) != null) method.Overrides.Remove(overridden);
        foreach (TypeDefinition type in AllTypes(module.Types))
            foreach (MethodDefinition method in type.Methods.Where(m => m.HasBody))
                foreach (Instruction instruction in method.Body.Instructions)
                {
                    var called = instruction.Operand as MethodReference;
                    if (called == null || called is GenericInstanceMethod) continue;
                    MethodDefinition baseMethod = hides(called);
                    if (baseMethod == null) continue;
                    instruction.Operand = module.ImportReference(baseMethod);
                    count++;
                }
        if (dropped.Count == 0) return count;
        foreach (TypeDefinition type in AllTypes(module.Types))
            foreach (InterfaceImplementation listed in type.Interfaces.ToArray())
            {
                TypeReference contract = listed.InterfaceType;
                while (contract is TypeSpecification) contract = ((TypeSpecification)contract).ElementType;
                if (!dropped.Contains(contract.FullName)) continue;
                bool own = type.Methods.Any(m => m.Overrides.Any(o =>
                {
                    TypeReference owner = o.DeclaringType;
                    while (owner is TypeSpecification) owner = ((TypeSpecification)owner).ElementType;
                    return owner.FullName == contract.FullName;
                }));
                if (own) continue;
                type.Interfaces.Remove(listed);
                count++;
            }
        return count + DropUniTaskValueTaskConversions(module, dropped);
    }

    // With the source interfaces gone, the conversion operators would pass a UniTask source where
    // the ValueTask constructor expects an IValueTaskSource. The only callers are the two AsValueTask
    // wrappers, which the game does not use. Keep the conversions in the other direction.
    static int DropUniTaskValueTaskConversions(ModuleDefinition module, HashSet<string> dropped)
    {
        TypeDefinition extensions = module.GetType("Cysharp.Threading.Tasks.UniTaskValueTaskExtensions");
        if (extensions == null) return 0;
        int count = 0;
        foreach (string arity in new[] { "", "`1" })
        {
            if (!dropped.Contains("KitCompat.System_Threading_Tasks_Sources_IValueTaskSource" + arity)) continue;
            TypeDefinition task = module.GetType("Cysharp.Threading.Tasks.UniTask" + arity);
            MethodDefinition wrapper = extensions.Methods.Single(m => m.Name == "AsValueTask" && m.IsStatic &&
                m.Parameters.Count == 1 && m.Parameters[0].ParameterType is ByReferenceType &&
                m.Parameters[0].ParameterType.GetElementType().FullName == task.FullName);
            MethodDefinition conversion = task.Methods.Single(m => m.Name == "op_Implicit" && m.IsStatic &&
                m.Parameters.Count == 1 && m.Parameters[0].ParameterType is ByReferenceType &&
                m.Parameters[0].ParameterType.GetElementType().FullName == task.FullName &&
                m.ReturnType.GetElementType().FullName == wrapper.ReturnType.GetElementType().FullName);
            extensions.Methods.Remove(wrapper);
            task.Methods.Remove(conversion);
            count += 2;
        }
        return count;
    }

    // For a class that keeps its listing of an interface, the interface's methods it doesn't implement
    // itself and a base class implements explicitly get an explicit implementation in the class that
    // calls the base class's (made assembly-visible: an explicit implementation is private).
    static int ForwardExplicitImplementations(ModuleDefinition module, TypeDefinition type, TypeDefinition contract, TypeReference contractReference)
    {
        int count = 0;
        foreach (MethodDefinition method in contract.Methods.Where(m => !m.IsStatic))
        {
            if (type.Methods.Any(m => m.Overrides.Any(o => o.Name == method.Name && o.DeclaringType.FullName == contractReference.FullName)) ||
                type.Methods.Any(m => m.IsVirtual && m.IsPublic && SameSignature(m, method)))
                continue;
#if VITAKIT_GENERIC_INTERFACE_BY_NAME
            // A generic interface's method names its parameters by the interface's generic parameters (T), which
            // SameSignature can't match against the class's (Newtonsoft's JArray implements IList<JToken>'s methods
            // publicly): a public virtual method of the same name and arity implements it. Without this switch the
            // interface's method is forwarded instead (OnInstance, below).
            if (contract.HasGenericParameters &&
                type.Methods.Any(m => m.IsVirtual && m.IsPublic && m.Name == method.Name && m.Parameters.Count == method.Parameters.Count))
                continue;
#endif
            MethodDefinition inherited = BaseExplicitImplementation(type.BaseType, method, contractReference.FullName);
            if (inherited == null || inherited.Module != module) continue;
            // The forward overrides the interface's method as the class lists it (IList<JToken>::IndexOf for a
            // generic interface), and calls the base's: a generic interface method or base class would need
            // their instances too, which it doesn't make.
            if (method.HasGenericParameters || inherited.DeclaringType.HasGenericParameters)
            {
                problems.Add(module.Name + ": ForwardExplicitImplementations can't forward generic " + contractReference.FullName + "::" +
                             method.Name + " to " + inherited.FullName + " for " + type.FullName);
                continue;
            }
            if (inherited.IsPrivate) inherited.IsAssembly = true;
            var forward = new MethodDefinition(contract.FullName + "." + method.Name,
                MethodAttributes.Private | MethodAttributes.Final | MethodAttributes.Virtual | MethodAttributes.NewSlot | MethodAttributes.HideBySig,
                inherited.ReturnType);
            foreach (ParameterDefinition parameter in inherited.Parameters)
                forward.Parameters.Add(new ParameterDefinition(parameter.Name, parameter.Attributes, parameter.ParameterType));
            ILProcessor il = forward.Body.GetILProcessor();
            il.Emit(OpCodes.Ldarg_0);
            foreach (ParameterDefinition parameter in forward.Parameters) il.Emit(OpCodes.Ldarg, parameter);
            il.Emit(OpCodes.Call, module.ImportReference(inherited));
            il.Emit(OpCodes.Ret);
            forward.Overrides.Add(contract.HasGenericParameters ? OnInstance(module, method, contractReference) : module.ImportReference(method));
            type.Methods.Add(forward);
            count++;
        }
        return count;
    }

    // An interface method as a member of the interface's instance (IList`1<JToken>), with the definition's own
    // signature (!0), as a MethodImpl names it.
    static MethodReference OnInstance(ModuleDefinition module, MethodDefinition method, TypeReference instance)
    {
        // Imported open (IList`1::IndexOf(!0)), then moved onto the instance: a !0 is written by position, so the
        // signature stays the definition's.
        MethodReference open = module.ImportReference(method);
        var reference = new MethodReference(open.Name, open.ReturnType, module.ImportReference(instance))
        {
            HasThis = open.HasThis,
            ExplicitThis = open.ExplicitThis,
            CallingConvention = open.CallingConvention,
        };
        foreach (ParameterDefinition parameter in open.Parameters) reference.Parameters.Add(new ParameterDefinition(parameter.ParameterType));
        return reference;
    }

    static bool SameSignature(MethodDefinition a, MethodDefinition b)
    {
        return a.Name == b.Name && a.ReturnType.FullName == b.ReturnType.FullName && a.Parameters.Count == b.Parameters.Count &&
               a.Parameters.Select(p => p.ParameterType.FullName).SequenceEqual(b.Parameters.Select(p => p.ParameterType.FullName));
    }

    // A type's definition, or null; one in an assembly that isn't found is listed as SKIPPED for the pass.
    static TypeDefinition ResolveOrSkip(TypeReference reference, string pass)
    {
        try { return reference.Resolve(); }
        catch (AssemblyResolutionException e)
        {
            skipped.Add(pass + " " + reference.FullName + ": " + e.Message);
            return null;
        }
    }

    // The nearest base class method that explicitly implements an interface method.
    static MethodDefinition BaseExplicitImplementation(TypeReference baseType, MethodDefinition method, string interfaceName)
    {
        for (TypeReference current = baseType; current != null;)
        {
            TypeDefinition definition = ResolveOrSkip(current, "ReimplementedInterfaces");
            if (definition == null) return null;
            MethodDefinition found = definition.Methods.FirstOrDefault(m =>
                m.Overrides.Any(o => o.Name == method.Name && o.DeclaringType.FullName == interfaceName));
            if (found != null) return found;
            current = definition.BaseType;
        }
        return null;
    }

    static bool BaseImplements(TypeReference baseType, string interfaceName)
    {
        for (TypeReference current = baseType; current != null;)
        {
            TypeDefinition definition = ResolveOrSkip(current, "ReimplementedInterfaces");
            if (definition == null) return false;
            if (definition.Interfaces.Any(i => i.InterfaceType.FullName == interfaceName || Extends(i.InterfaceType, interfaceName))) return true;
            current = definition.BaseType;
        }
        return false;
    }

    static bool Extends(TypeReference contract, string interfaceName)
    {
        TypeDefinition definition = ResolveOrSkip(contract, "ReimplementedInterfaces");
        return definition != null && definition.Interfaces.Any(i => i.InterfaceType.FullName == interfaceName || Extends(i.InterfaceType, interfaceName));
    }

    // A constrained call on a struct reached through a void* ("((Guid*)ptr)->ToString()": call
    // IntPtr::op_Explicit returning void*, then constrained. Guid). The target's IL2CPP types the value
    // as System.Void and stops ("Attempting to constrain a value of type 'System.Void'"); the one such
    // method, in Rewired_Windows, writes a device dump to the console. A void method like that gets
    // an empty body; any other is reported (UNRESOLVED).
    static int EmptyPointerConstrainedCalls(ModuleDefinition module)
    {
        int count = 0;
        foreach (TypeDefinition type in AllTypes(module.Types))
        foreach (MethodDefinition method in type.Methods.Where(m => m.HasBody))
        {
            bool found = method.Body.Instructions.Any(i => i.OpCode == OpCodes.Constrained && i.Previous != null &&
                i.Previous.Operand is MethodReference && ((MethodReference)i.Previous.Operand).ReturnType.FullName == "System.Void*");
            if (!found) continue;
            if (method.ReturnType.FullName != "System.Void")
            {
                problems.Add(module.Name + ": constrained call through void* in " + method.FullName);
                continue;
            }
            method.Body = new MethodBody(method);
            method.Body.GetILProcessor().Emit(OpCodes.Ret);
            count++;
        }
        return count;
    }

    // Default interface methods (C# 8): an interface method with a body. Mono 2018 has none. The
    // game's one, IFsmStateActionGUI.OnGUI, is empty, and its implementers (PlayMaker actions) all
    // inherit FsmStateAction.OnGUI, so it becomes abstract. One with a body, or an implementer that
    // would be left without the method, is reported instead (UNRESOLVED), for a rule of its own.
    static int DefaultInterfaceMethods(ModuleDefinition module)
    {
        int count = 0;
        var types = AllTypes(module.Types).ToArray();
        foreach (TypeDefinition contract in types.Where(t => t.IsInterface))
        foreach (MethodDefinition method in contract.Methods.Where(m => m.HasBody && !m.IsStatic).ToArray())
        {
            bool empty = method.Body.Instructions.All(i => i.OpCode == OpCodes.Nop || i.OpCode == OpCodes.Ret) && method.ReturnType.FullName == "System.Void";
            var missing = types.Where(t => !t.IsInterface && t.Interfaces.Any(i => i.InterfaceType.FullName == contract.FullName) &&
                                           !Implements(t, method)).Select(t => t.FullName).ToArray();
            if (!empty || missing.Length > 0)
            {
                problems.Add(module.Name + ": default interface method " + method.FullName +
                             (empty ? " not implemented by " + string.Join(", ", missing) : " has a body"));
                continue;
            }
            method.Body = null;
            method.IsAbstract = true;
            method.IsVirtual = true;
            method.IsNewSlot = true;
            count++;
        }
        return count;
    }

    // Whether a class or its bases have a public virtual method of the interface method's name and
    // parameters, or an explicit implementation of it.
    static bool Implements(TypeDefinition type, MethodDefinition method)
    {
        for (TypeDefinition current = type; current != null;)
        {
            if (current.Methods.Any(m => m.Overrides.Any(o => o.Name == method.Name && o.DeclaringType.FullName == method.DeclaringType.FullName)))
                return true;
            if (current.Methods.Any(m => m.IsVirtual && m.IsPublic && m.Name == method.Name && m.Parameters.Count == method.Parameters.Count &&
                                         m.Parameters.Select(p => p.ParameterType.FullName).SequenceEqual(method.Parameters.Select(p => p.ParameterType.FullName))))
                return true;
            current = current.BaseType == null ? null : ResolveOrSkip(current.BaseType, "DefaultInterfaceMethods");
        }
        return false;
    }
}
