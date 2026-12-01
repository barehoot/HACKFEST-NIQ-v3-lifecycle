// Talent 360i pilot setup (Windows, .NET Framework 4.x, C# 5). No admin rights needed.
//
// The packaged app is a zip appended to this exe: [exe][zip][8-byte zip length][8-byte "T360IPKG"].
// Setup unpacks it to %LOCALAPPDATA%\Programs\Talent360i, keeps the database, settings and licence
// of an earlier install, adds Desktop and Start-menu shortcuts and an "Apps & features" entry,
// then starts Talent 360i.   Talent360i-Setup.exe /S  installs without any window.
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.IO.Compression;
using System.Reflection;
using System.Text;
using System.Threading;
using System.Windows.Forms;

namespace Talent360iSetup
{
    static class Program
    {
        public const string AppName = "Talent 360i";
        public static readonly string InstallDir = Path.Combine(
            Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData), "Programs", "Talent360i");

        [STAThread]
        static int Main(string[] args)
        {
            bool silent = args.Length > 0 && (args[0] == "/S" || args[0] == "/s");
            if (silent)
            {
                try { Installer.Install(null); return 0; }
                catch (Exception ex) { Console.Error.WriteLine(ex); return 1; }
            }
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new SetupForm());
            return 0;
        }
    }

    static class Installer
    {
        static readonly byte[] Magic = Encoding.ASCII.GetBytes("T360IPKG");
        // Kept from an earlier install: the pilot's data, its settings and its licence clock.
        static readonly string[] KeepIfPresent = { "db/", "logs/", ".env", "Talent360i_phase11C_fixed_remote_hybrid/.env", "licence_config.json" };

        public static void Install(Action<int, int, string> progress)
        {
            StopRunningCopy();
            string self = Assembly.GetExecutingAssembly().Location;
            using (FileStream fs = new FileStream(self, FileMode.Open, FileAccess.Read, FileShare.Read))
            {
                byte[] trailer = new byte[16];
                fs.Seek(-16, SeekOrigin.End);
                ReadExactly(fs, trailer, 16);
                for (int i = 0; i < 8; i++)
                    if (trailer[8 + i] != Magic[i]) throw new InvalidDataException("This setup file is damaged (no payload). Download it again.");
                long length = BitConverter.ToInt64(trailer, 0);
                long offset = fs.Length - 16 - length;
                using (SubStream payload = new SubStream(fs, offset, length))
                using (ZipArchive zip = new ZipArchive(payload, ZipArchiveMode.Read))
                {
                    Directory.CreateDirectory(Program.InstallDir);
                    string root = Path.GetFullPath(Program.InstallDir) + Path.DirectorySeparatorChar;
                    int total = zip.Entries.Count, done = 0;
                    foreach (ZipArchiveEntry entry in zip.Entries)
                    {
                        done++;
                        string name = entry.FullName.Replace('\\', '/');
                        string target = Path.GetFullPath(Path.Combine(Program.InstallDir, name));
                        if (!target.StartsWith(root, StringComparison.OrdinalIgnoreCase)) continue;  // no path traversal
                        if (name.EndsWith("/")) { Directory.CreateDirectory(target); continue; }
                        if (Keep(name) && File.Exists(target)) continue;
                        Directory.CreateDirectory(Path.GetDirectoryName(target));
                        using (Stream src = entry.Open())
                        using (FileStream dst = new FileStream(target, FileMode.Create, FileAccess.Write))
                        {
                            src.CopyTo(dst, 1 << 16);
                        }
                        if (progress != null && (done % 25 == 0 || done == total)) progress(done, total, name);
                    }
                }
            }
            Shortcuts();
            RegisterUninstall();
        }

        static bool Keep(string name)
        {
            foreach (string k in KeepIfPresent)
                if (k.EndsWith("/") ? name.StartsWith(k, StringComparison.OrdinalIgnoreCase) : string.Equals(name, k, StringComparison.OrdinalIgnoreCase))
                    return true;
            return false;
        }

        static void ReadExactly(Stream s, byte[] buffer, int count)
        {
            int read = 0;
            while (read < count)
            {
                int n = s.Read(buffer, read, count - read);
                if (n <= 0) throw new EndOfStreamException();
                read += n;
            }
        }

        static void StopRunningCopy()
        {
            string root = Path.GetFullPath(Program.InstallDir);
            foreach (string name in new string[] { "Talent360i", "python" })
            {
                foreach (Process p in Process.GetProcessesByName(name))
                {
                    try
                    {
                        if (p.MainModule.FileName.StartsWith(root, StringComparison.OrdinalIgnoreCase))
                        {
                            p.Kill();
                            p.WaitForExit(10000);
                        }
                    }
                    catch (Exception) { }
                }
            }
        }

        static void Shortcuts()
        {
            string exe = Path.Combine(Program.InstallDir, "Talent360i.exe");
            string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
            string programs = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
            Link(Path.Combine(desktop, "Talent 360i.lnk"), exe, "", "Start Talent 360i (capability pilot)");
            Link(Path.Combine(programs, "Talent 360i.lnk"), exe, "", "Start Talent 360i (capability pilot)");
            Link(Path.Combine(programs, "Uninstall Talent 360i.lnk"), exe, "--uninstall", "Remove Talent 360i");
        }

        static void Link(string path, string target, string arguments, string description)
        {
            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            object shell = Activator.CreateInstance(shellType);
            object lnk = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { path });
            Type t = lnk.GetType();
            t.InvokeMember("TargetPath", BindingFlags.SetProperty, null, lnk, new object[] { target });
            t.InvokeMember("Arguments", BindingFlags.SetProperty, null, lnk, new object[] { arguments });
            t.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, lnk, new object[] { Program.InstallDir });
            t.InvokeMember("IconLocation", BindingFlags.SetProperty, null, lnk, new object[] { target + ",0" });
            t.InvokeMember("Description", BindingFlags.SetProperty, null, lnk, new object[] { description });
            t.InvokeMember("Save", BindingFlags.InvokeMethod, null, lnk, null);
        }

        static void RegisterUninstall()
        {
            using (Microsoft.Win32.RegistryKey key = Microsoft.Win32.Registry.CurrentUser.CreateSubKey(
                @"Software\Microsoft\Windows\CurrentVersion\Uninstall\Talent360i"))
            {
                string exe = Path.Combine(Program.InstallDir, "Talent360i.exe");
                key.SetValue("DisplayName", "Talent 360i (capability pilot)");
                key.SetValue("Publisher", "Talent 360i pilot");
                key.SetValue("DisplayIcon", exe);
                key.SetValue("InstallLocation", Program.InstallDir);
                key.SetValue("UninstallString", "\"" + exe + "\" --uninstall");
                key.SetValue("NoModify", 1, Microsoft.Win32.RegistryValueKind.DWord);
                key.SetValue("NoRepair", 1, Microsoft.Win32.RegistryValueKind.DWord);
            }
        }
    }

    // A read-only, seekable window onto part of the setup exe (the appended zip).
    class SubStream : Stream
    {
        readonly Stream inner;
        readonly long start, length;
        long position;

        public SubStream(Stream inner, long start, long length) { this.inner = inner; this.start = start; this.length = length; }
        public override bool CanRead { get { return true; } }
        public override bool CanSeek { get { return true; } }
        public override bool CanWrite { get { return false; } }
        public override long Length { get { return length; } }
        public override long Position { get { return position; } set { position = value; } }
        public override void Flush() { }
        public override void SetLength(long value) { throw new NotSupportedException(); }
        public override void Write(byte[] buffer, int offset, int count) { throw new NotSupportedException(); }

        public override long Seek(long offset, SeekOrigin origin)
        {
            long target = origin == SeekOrigin.Begin ? offset : origin == SeekOrigin.Current ? position + offset : length + offset;
            if (target < 0) throw new IOException("Seek before start");
            position = target;
            return position;
        }

        public override int Read(byte[] buffer, int offset, int count)
        {
            long remaining = length - position;
            if (remaining <= 0) return 0;
            if (count > remaining) count = (int)remaining;
            inner.Seek(start + position, SeekOrigin.Begin);
            int n = inner.Read(buffer, offset, count);
            position += n;
            return n;
        }
    }

    class SetupForm : Form
    {
        readonly Button install = new Button();
        readonly ProgressBar bar = new ProgressBar();
        readonly Label status = new Label();

        public SetupForm()
        {
            Text = "Talent 360i pilot setup";
            FormBorderStyle = FormBorderStyle.FixedDialog;
            StartPosition = FormStartPosition.CenterScreen;
            MaximizeBox = false;
            ClientSize = new Size(500, 230);
            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch (Exception) { }

            Label title = new Label();
            title.Text = "Install Talent 360i";
            title.Font = new Font("Segoe UI", 14f, FontStyle.Bold);
            title.SetBounds(20, 16, 460, 32);
            Label body = new Label();
            body.Text = "Talent 360i runs entirely on this computer. Everything it needs is included; no administrator "
                        + "rights or downloads are required.\r\n\r\nInstall folder: " + Program.InstallDir;
            body.Font = new Font("Segoe UI", 9f);
            body.SetBounds(20, 52, 460, 76);
            bar.SetBounds(20, 136, 460, 18);
            status.Font = new Font("Segoe UI", 8.5f);
            status.SetBounds(20, 158, 460, 20);
            install.Text = "Install";
            install.Font = new Font("Segoe UI", 10f, FontStyle.Bold);
            install.SetBounds(370, 186, 110, 32);
            install.Click += OnInstall;
            Controls.AddRange(new Control[] { title, body, bar, status, install });
            AcceptButton = install;
        }

        void OnInstall(object sender, EventArgs e)
        {
            install.Enabled = false;
            status.Text = "Installing...";
            Thread worker = new Thread(delegate()
            {
                try
                {
                    Installer.Install(delegate(int done, int total, string name)
                    {
                        BeginInvoke(new MethodInvoker(delegate
                        {
                            bar.Maximum = total;
                            bar.Value = Math.Min(done, total);
                            status.Text = string.Format("Installing... {0} of {1} files", done, total);
                        }));
                    });
                    BeginInvoke(new MethodInvoker(Finished));
                }
                catch (Exception ex)
                {
                    BeginInvoke(new MethodInvoker(delegate
                    {
                        MessageBox.Show("Setup could not finish: " + ex.Message, Program.AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
                        install.Enabled = true;
                        status.Text = "";
                    }));
                }
            });
            worker.IsBackground = true;
            worker.Start();
        }

        void Finished()
        {
            status.Text = "Installed.";
            MessageBox.Show("Talent 360i is installed. It starts now; next time, open it from the 'Talent 360i' icon on your desktop.",
                            Program.AppName, MessageBoxButtons.OK, MessageBoxIcon.Information);
            try { Process.Start(Path.Combine(Program.InstallDir, "Talent360i.exe")); } catch (Exception) { }
            Close();
        }
    }
}
