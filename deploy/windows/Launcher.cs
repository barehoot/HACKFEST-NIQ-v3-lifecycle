// Talent 360i launcher for the one-laptop pilot (Windows, .NET Framework 4.x, C# 5).
//
// Double-click: starts the bundled Python runtime running start.py (API, portal and worker) with no
// console window, shows a small "Starting..." window, opens the browser when the portal answers, and
// stays in the system tray (Open / Logs / Stop and exit). A second double-click just opens the browser.
// Free ports are picked automatically when 8000 / 8010 are taken. Output goes to logs\launcher.log.
//
//   Talent360i.exe              start (or open the running copy)
//   Talent360i.exe --uninstall  remove shortcuts and the install folder (asks first)
using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Net;
using System.Net.Sockets;
using System.Threading;
using System.Windows.Forms;

namespace Talent360i
{
    static class Launcher
    {
        const string AppName = "Talent 360i";
        static string baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
        static string stateFile = Path.Combine(baseDir, "logs", "launcher.port");
        static Process server;
        static NotifyIcon tray;
        static StreamWriter log;
        static string url;
        static readonly object logLock = new object();

        [STAThread]
        static int Main(string[] args)
        {
            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            if (args.Length > 0 && args[0] == "--uninstall") return Uninstall();

            bool first;
            using (Mutex mutex = new Mutex(true, "Local\\Talent360iLauncher", out first))
            {
                if (!first)
                {
                    string running = ReadRunningUrl();
                    if (running != null) OpenBrowser(running);
                    return 0;
                }
                return Run();
            }
        }

        static int Run()
        {
            Directory.CreateDirectory(Path.Combine(baseDir, "logs"));
            log = new StreamWriter(Path.Combine(baseDir, "logs", "launcher.log"), true);
            log.AutoFlush = true;
            Log("---- launcher start " + DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss"));

            string python = Path.Combine(baseDir, "runtime", "python.exe");
            string start = Path.Combine(baseDir, "start.py");
            if (!File.Exists(python) || !File.Exists(start))
            {
                MessageBox.Show("Talent 360i is not installed completely (runtime or start.py missing). Please run the setup again.",
                                AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }

            int portalPort = FreePort(8010), apiPort = FreePort(apiPreferred(portalPort));
            url = string.Format("http://127.0.0.1:{0}/login", portalPort);

            ProcessStartInfo psi = new ProcessStartInfo(python, "\"" + start + "\"");
            psi.WorkingDirectory = baseDir;
            psi.UseShellExecute = false;
            psi.CreateNoWindow = true;
            psi.RedirectStandardOutput = true;
            psi.RedirectStandardError = true;
            psi.EnvironmentVariables["TALENT360_PORTAL_PORT"] = portalPort.ToString();
            psi.EnvironmentVariables["TALENT360_API_PORT"] = apiPort.ToString();
            psi.EnvironmentVariables["PYTHONUTF8"] = "1";
            psi.EnvironmentVariables["PYTHONIOENCODING"] = "utf-8";
            psi.EnvironmentVariables["PYTHONNOUSERSITE"] = "1";
            psi.EnvironmentVariables["HF_HUB_OFFLINE"] = "1";
            psi.EnvironmentVariables["ANONYMIZED_TELEMETRY"] = "False";

            server = new Process();
            server.StartInfo = psi;
            server.OutputDataReceived += delegate(object s, DataReceivedEventArgs e) { if (e.Data != null) Log(e.Data); };
            server.ErrorDataReceived += delegate(object s, DataReceivedEventArgs e) { if (e.Data != null) Log(e.Data); };
            try
            {
                server.Start();
            }
            catch (Exception ex)
            {
                MessageBox.Show("Talent 360i could not start: " + ex.Message, AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }
            server.BeginOutputReadLine();
            server.BeginErrorReadLine();
            Log(string.Format("started python pid {0}; portal {1}, api {2}", server.Id, portalPort, apiPort));

            Splash splash = new Splash();
            bool ready = false;
            Thread waiter = new Thread(delegate()
            {
                DateTime deadline = DateTime.Now.AddMinutes(5);
                while (DateTime.Now < deadline && !server.HasExited)
                {
                    if (Answers(url)) { ready = true; break; }
                    Thread.Sleep(1000);
                }
                splash.BeginInvoke(new MethodInvoker(splash.Close));
            });
            waiter.IsBackground = true;
            splash.Shown += delegate { waiter.Start(); };  // the window handle exists before the waiter can close it
            Application.Run(splash);

            if (!ready)
            {
                string tail = Tail(Path.Combine(baseDir, "logs", "launcher.log"), 25);
                StopServer();
                MessageBox.Show("Talent 360i did not start. The last lines of the log are below; the full log is in the "
                                + "'logs' folder of the install directory.\r\n\r\n" + tail, AppName, MessageBoxButtons.OK, MessageBoxIcon.Error);
                return 1;
            }

            File.WriteAllText(stateFile, url);
            OpenBrowser(url);
            ShowTray();
            server.EnableRaisingEvents = true;
            server.Exited += delegate
            {
                if (tray != null) tray.Visible = false;
                Log("python exited with code " + SafeExitCode());
                Application.Exit();
            };
            Application.ApplicationExit += delegate { StopServer(); };
            Application.Run();
            StopServer();
            try { File.Delete(stateFile); } catch (IOException) { }
            return 0;
        }

        static int apiPreferred(int portalPort) { return portalPort == 8010 ? 8000 : portalPort + 1; }

        static int FreePort(int preferred)
        {
            for (int port = preferred; port < preferred + 200; port++)
            {
                TcpListener probe = null;
                try
                {
                    probe = new TcpListener(IPAddress.Loopback, port);
                    probe.Start();
                    return port;
                }
                catch (SocketException) { }
                finally { if (probe != null) probe.Stop(); }
            }
            return preferred;
        }

        static bool Answers(string target)
        {
            try
            {
                HttpWebRequest req = (HttpWebRequest)WebRequest.Create(target);
                req.Timeout = 2000;
                req.AllowAutoRedirect = false;
                req.Proxy = null;
                using (HttpWebResponse resp = (HttpWebResponse)req.GetResponse())
                {
                    return (int)resp.StatusCode < 500;
                }
            }
            catch (WebException ex)
            {
                HttpWebResponse resp = ex.Response as HttpWebResponse;
                return resp != null && (int)resp.StatusCode < 500;
            }
            catch (Exception) { return false; }
        }

        static string ReadRunningUrl()
        {
            try
            {
                string value = File.ReadAllText(stateFile).Trim();
                return value.StartsWith("http://127.0.0.1:") ? value : null;
            }
            catch (Exception) { return null; }
        }

        static void OpenBrowser(string target)
        {
            try { Process.Start(new ProcessStartInfo(target) { UseShellExecute = true }); }
            catch (Exception ex) { Log("browser: " + ex.Message); }
        }

        static void ShowTray()
        {
            tray = new NotifyIcon();
            tray.Icon = AppIcon();
            tray.Text = AppName + " (running)";
            ContextMenuStrip menu = new ContextMenuStrip();
            menu.Items.Add("Open Talent 360i", null, delegate { OpenBrowser(url); });
            menu.Items.Add("Open the log folder", null, delegate { Process.Start("explorer.exe", "\"" + Path.Combine(baseDir, "logs") + "\""); });
            menu.Items.Add(new ToolStripSeparator());
            menu.Items.Add("Stop Talent 360i and exit", null, delegate
            {
                tray.Visible = false;
                StopServer();
                Application.Exit();
            });
            tray.ContextMenuStrip = menu;
            tray.DoubleClick += delegate { OpenBrowser(url); };
            tray.Visible = true;
            tray.ShowBalloonTip(5000, AppName, "Talent 360i is running. Use this icon to open it again or to stop it.", ToolTipIcon.Info);
        }

        static Icon AppIcon()
        {
            try { return Icon.ExtractAssociatedIcon(Application.ExecutablePath); }
            catch (Exception) { return SystemIcons.Application; }
        }

        static void StopServer()
        {
            try
            {
                if (server != null && !server.HasExited)
                {
                    Log("stopping python pid " + server.Id);
                    ProcessStartInfo kill = new ProcessStartInfo("taskkill", string.Format("/PID {0} /T /F", server.Id));
                    kill.CreateNoWindow = true;
                    kill.UseShellExecute = false;
                    Process p = Process.Start(kill);
                    p.WaitForExit(15000);
                }
            }
            catch (Exception ex) { Log("stop: " + ex.Message); }
        }

        static string SafeExitCode()
        {
            try { return server.ExitCode.ToString(); } catch (Exception) { return "?"; }
        }

        static void Log(string line)
        {
            lock (logLock)
            {
                try { if (log != null) log.WriteLine(line); } catch (Exception) { }
            }
        }

        static string Tail(string path, int lines)
        {
            try
            {
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.Read, FileShare.ReadWrite))
                using (StreamReader reader = new StreamReader(fs))
                {
                    string[] all = reader.ReadToEnd().Split('\n');
                    int from = Math.Max(0, all.Length - lines);
                    return string.Join("\n", all, from, all.Length - from);
                }
            }
            catch (Exception) { return "(no log)"; }
        }

        static int Uninstall()
        {
            if (MessageBox.Show("Remove Talent 360i and its pilot data from this computer?", AppName, MessageBoxButtons.YesNo,
                                MessageBoxIcon.Question) != DialogResult.Yes) return 0;
            foreach (Process p in Process.GetProcessesByName("python"))
            {
                try { if (p.MainModule.FileName.StartsWith(baseDir, StringComparison.OrdinalIgnoreCase)) p.Kill(); } catch (Exception) { }
            }
            string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
            string programs = Environment.GetFolderPath(Environment.SpecialFolder.Programs);
            foreach (string link in new string[] { Path.Combine(desktop, "Talent 360i.lnk"), Path.Combine(programs, "Talent 360i.lnk"),
                                                   Path.Combine(programs, "Uninstall Talent 360i.lnk") })
            {
                try { File.Delete(link); } catch (Exception) { }
            }
            try { Microsoft.Win32.Registry.CurrentUser.DeleteSubKeyTree(@"Software\Microsoft\Windows\CurrentVersion\Uninstall\Talent360i", false); }
            catch (Exception) { }
            // The folder can't delete itself while this exe runs: a hidden cmd removes it a few seconds later.
            ProcessStartInfo rm = new ProcessStartInfo("cmd.exe", string.Format("/c timeout /t 3 /nobreak >nul & rmdir /s /q \"{0}\"", baseDir));
            rm.CreateNoWindow = true;
            rm.UseShellExecute = false;
            Process.Start(rm);
            MessageBox.Show("Talent 360i was removed.", AppName, MessageBoxButtons.OK, MessageBoxIcon.Information);
            return 0;
        }
    }

    class Splash : Form
    {
        public Splash()
        {
            Text = "Talent 360i";
            FormBorderStyle = FormBorderStyle.FixedDialog;
            StartPosition = FormStartPosition.CenterScreen;
            MaximizeBox = false;
            MinimizeBox = false;
            ClientSize = new Size(420, 150);
            Label title = new Label();
            title.Text = "Starting Talent 360i...";
            title.Font = new Font("Segoe UI", 12f, FontStyle.Bold);
            title.SetBounds(20, 18, 380, 28);
            Label note = new Label();
            note.Text = "This takes up to a minute (longer the very first time). Your browser opens by itself.";
            note.Font = new Font("Segoe UI", 9f);
            note.SetBounds(20, 48, 380, 36);
            ProgressBar bar = new ProgressBar();
            bar.Style = ProgressBarStyle.Marquee;
            bar.MarqueeAnimationSpeed = 30;
            bar.SetBounds(20, 92, 380, 18);
            Label build = new Label();
            build.Text = "Gamma version · test build";
            build.Font = new Font("Segoe UI", 8f, FontStyle.Italic);
            build.ForeColor = Color.DimGray;
            build.SetBounds(20, 120, 380, 18);
            Controls.Add(title);
            Controls.Add(note);
            Controls.Add(bar);
            Controls.Add(build);
            try { Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath); } catch (Exception) { }
        }
    }
}
