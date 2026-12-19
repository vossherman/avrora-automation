using System;
using System.IO;
using System.Text;
using System.Runtime.InteropServices.ComTypes;
using System.IO.Compression;
using System.Reflection;
using System.Windows.Forms;
using System.Runtime.InteropServices;
using System.Security.Cryptography;

[assembly: AssemblyTitle("Установка помощника Авроры")]
[assembly: AssemblyProduct("Аврора · Помощник")]
[assembly: AssemblyVersion("1.0.0.0")]

public static class Setup
{
    const string Title = "Аврора · Помощник";
    const string Link = "Аврора — Помощник.lnk";

    // Use the Unicode shell interface for Cyrillic profiles and shortcut names.
    [ComImport, Guid("00021401-0000-0000-C000-000000000046")]
    private class ShellLink { }

    [ComImport, Guid("000214F9-0000-0000-C000-000000000046"), InterfaceType(ComInterfaceType.InterfaceIsIUnknown)]
    private interface IShellLinkW
    {
        void GetPath([Out, MarshalAs(UnmanagedType.LPWStr)] StringBuilder path, int size, IntPtr find, uint flags);
        void GetIDList(out IntPtr list);
        void SetIDList(IntPtr list);
        void GetDescription(IntPtr text, int size);
        void SetDescription([MarshalAs(UnmanagedType.LPWStr)] string text);
        void GetWorkingDirectory(IntPtr text, int size);
        void SetWorkingDirectory([MarshalAs(UnmanagedType.LPWStr)] string path);
        void GetArguments(IntPtr text, int size);
        void SetArguments([MarshalAs(UnmanagedType.LPWStr)] string args);
        void GetHotkey(out short key);
        void SetHotkey(short key);
        void GetShowCmd(out int show);
        void SetShowCmd(int show);
        void GetIconLocation(IntPtr path, int size, out int index);
        void SetIconLocation([MarshalAs(UnmanagedType.LPWStr)] string path, int index);
        void SetRelativePath([MarshalAs(UnmanagedType.LPWStr)] string path, uint reserved);
        void Resolve(IntPtr window, uint flags);
        void SetPath([MarshalAs(UnmanagedType.LPWStr)] string path);
    }

    // Install each build in its own directory. An interrupted upgrade leaves
    // the old copy and the existing desktop shortcut intact.
    public static string Install(string programs, string desktop)
    {
        if (String.IsNullOrEmpty(programs) || !Directory.Exists(desktop))
            throw new IOException("Не удалось определить папку программ или рабочий стол.");
        string owner = Path.Combine(programs, "AvroraAssistant");
        string link = Path.Combine(desktop, Link);
        string app;
        using (var stream = typeof(Setup).Assembly.GetManifestResourceStream("payload.zip"))
        using (var hash = SHA256.Create())
        {
            string id = BitConverter.ToString(hash.ComputeHash(stream), 0, 8).Replace("-", "");
            app = Path.Combine(owner, typeof(Setup).Assembly.GetName().Version.ToString(3) + "-" + id);
            if (!Directory.Exists(app))
            {
                string stage = Path.Combine(owner, ".tmp-" + Guid.NewGuid().ToString("N").Substring(0, 12));
                stream.Position = 0;
                try
                {
                    using (var payload = new ZipArchive(stream, ZipArchiveMode.Read))
                        payload.ExtractToDirectory(stage);
                    Directory.Move(stage, app);
                }
                finally
                {
                    if (Directory.Exists(stage)) Directory.Delete(stage, true);
                }
            }
        }
        string python = Path.Combine(app, "runtime", "pythonw.exe");
        string start = Path.Combine(app, "launch.pyw");
        if (!File.Exists(python) || !File.Exists(start))
            throw new IOException("Копия повреждена. Закройте помощник и переименуйте папку " + app);
        var shortcut = (IShellLinkW)new ShellLink();
        var file = (IPersistFile)shortcut;
        string temp = Path.Combine(desktop, Guid.NewGuid().ToString("N") + ".lnk");
        try
        {
            if (File.Exists(link))
            {
                file.Load(link, 0);
                var buffer = new StringBuilder(1024);
                shortcut.GetPath(buffer, buffer.Capacity, IntPtr.Zero, 0);
                string target = buffer.ToString();
                if (String.IsNullOrEmpty(target) || !Path.GetFullPath(target).StartsWith(
                        Path.GetFullPath(owner) + Path.DirectorySeparatorChar, StringComparison.OrdinalIgnoreCase))
                    throw new IOException("На рабочем столе есть другой ярлык с таким именем. Переименуйте его и повторите установку.");
            }
            shortcut.SetPath(python);
            shortcut.SetArguments("-B \"" + start + "\"");
            shortcut.SetWorkingDirectory(app);
            shortcut.SetDescription(Title);
            shortcut.SetIconLocation(Path.Combine(app, "assistant.ico"), 0);
            file.Save(temp, true);
            if (File.Exists(link)) File.Replace(temp, link, null);
            else File.Move(temp, link);
        }
        finally
        {
            if (File.Exists(temp)) File.Delete(temp);
            Marshal.ReleaseComObject(shortcut);
        }
        return app;
    }

    [STAThread]
    static int Main()
    {
        Application.EnableVisualStyles();
        try
        {
            string local = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
            if (String.IsNullOrEmpty(local)) throw new IOException("Папка локальных приложений недоступна.");
            using (var form = new Form())
            {
                form.Text = Title;
                form.StartPosition = FormStartPosition.CenterScreen;
                form.FormBorderStyle = FormBorderStyle.FixedDialog;
                form.ControlBox = false;
                form.ClientSize = new System.Drawing.Size(390, 82);
                form.Controls.Add(new Label { Text = "Устанавливаем помощник и библиотеки…",
                    AutoSize = true, Left = 18, Top = 18 });
                form.Controls.Add(new ProgressBar { Style = ProgressBarStyle.Marquee,
                    Left = 20, Top = 46, Width = 350, Height = 12 });
                form.Show();
                form.Refresh();
                Install(Path.Combine(local, "Programs"), desktop);
            }
            MessageBox.Show("Установка завершена. Откройте «Аврора — Помощник» на рабочем столе.",
                            Title, MessageBoxButtons.OK, MessageBoxIcon.Information);
            return 0;
        }
        catch (Exception ex)
        {
            MessageBox.Show("Не удалось завершить установку.\n\n" + ex.Message,
                            Title, MessageBoxButtons.OK, MessageBoxIcon.Error);
            return 1;
        }
    }
}
