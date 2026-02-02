import os
import csv
import shutil
import pandas as pd
from datetime import datetime
from contextlib import contextmanager
from PIL import Image
import win32wnet
import win32netcon
import logging
import subprocess

# Suppress paramiko logs
paramiko_logger = logging.getLogger("paramiko")
paramiko_logger.setLevel(logging.WARNING)

# logging.getLogger("paramiko").setLevel(logging.DEBUG)

if not paramiko_logger.hasHandlers():
    handler = logging.StreamHandler()
    formatter = logging.Formatter('%(asctime)s - %(name)s - %(levelname)s - %(message)s')
    handler.setFormatter(formatter)
    paramiko_logger.addHandler(handler)
    
# Load configuration
import json
with open("config.json") as f:
    config = json.load(f)

SFTP_ROOT = config["backup_folder_root"]
PROCESSED_ROOT = config["processed_images_root"]
LOG_ROOT = config["logs_root"]
SFTP_CONFIG = config["sftp"]
NETWORK_CONFIG = config["network"]
folders_to_process_csv = config["folders_to_process_csv"]

RUN_TIMESTAMP = datetime.now().strftime("%Y%m%d_%H%M%S")

from contextlib import contextmanager
import win32wnet
import win32netcon


def log(msg, logfile):
    with open(logfile, "a", encoding="utf-8") as f:
        f.write(f"{datetime.now().isoformat()} - {msg}\n")

# def get_jpeg_quality(file_size_bytes):
#     size_mb = file_size_bytes / (1024 * 1024)
#     if size_mb > 10:
#         return 40  # ~80-90% reduction
#     elif size_mb > 5:
#         return 65  # Aim ~2MB for 5MB
#     elif size_mb > 1:
#         return 80
#     else:
#         return 90


def get_jpeg_quality(file_size_bytes):
    size_mb = file_size_bytes / (1024 * 1024)

    if size_mb > 10:
        return 90
    elif size_mb > 5:
        return 75
    elif size_mb > 1:
        return 50
    else:
        return 30

def compress_image(path, error_log):
    try:
        orig_size = os.path.getsize(path)
        if orig_size < 300_000:  # Skip files below 300KB
            return False, orig_size, orig_size

        ext = os.path.splitext(path)[1].lower()
        img = Image.open(path).convert("RGB")

        # Remove metadata by re-creating image
        data = list(img.getdata())
        clean_img = Image.new(img.mode, img.size)
        clean_img.putdata(data)

        # Save with compression settings based on file type
        if ext in [".jpg", ".jpeg"]:
            quality = get_jpeg_quality(orig_size)
            clean_img.save(
                path, 
                "JPEG", 
                quality=quality, 
                optimize=True, 
                progressive=True,
                subsampling=0  # Disable chroma subsampling for better quality [web:7][web:11]
            )
        elif ext == ".png":
            clean_img.save(path, "PNG", optimize=True)

        comp_size = os.path.getsize(path)
        return True, orig_size, comp_size

    except Exception as e:
        log(f"ERROR: Failed to compress {path} | {e}", error_log)
        return False, 0, 0

    
import paramiko
import logging
import os

def sftp_backup_file(local_file, folder_name, file_name, sftp):
    remote_folder = os.path.join(SFTP_ROOT, folder_name).replace("\\", "/")
    remote_file = os.path.join(remote_folder, file_name).replace("\\", "/")

    try:
        # Navigate or create remote folders
        try:
            sftp.chdir(remote_folder)
            print(f"[INFO] Remote folder exists: {remote_folder}")
        except IOError:
            print(f"[INFO] Remote folder does not exist, creating: {remote_folder}")
            parts = remote_folder.strip("/").split("/")
            current_path = ""
            for part in parts:
                current_path = f"{current_path}/{part}"
                try:
                    sftp.chdir(current_path)
                except IOError:
                    sftp.mkdir(current_path)
                    sftp.chdir(current_path)

        print(f"[INFO] Uploading {local_file} to {remote_file}")
        sftp.put(local_file, remote_file)
        print(f"[SUCCESS] Upload completed.")
        return True, None

    except Exception as e:
        print(f"[ERROR] SFTP backup failed: {str(e)}")
        return False, str(e)

             
def get_all_processed_files(folder_log_dir):
    all_processed_files = set()
    if not os.path.exists(folder_log_dir):
        return all_processed_files
    for fname in os.listdir(folder_log_dir):
        if fname.startswith("processed_") and fname.endswith(".csv"):
            fpath = os.path.join(folder_log_dir, fname)
            try:
                df = pd.read_csv(fpath)
                all_processed_files.update(df['image-file-name'].dropna().tolist())
            except Exception:
                pass
    return all_processed_files

def write_to_timestamped_processed(folder_name, row, batch_num):
    # Log directory remains fixed: logs/<folder_name>/
    folder_log_dir = os.path.join(LOG_ROOT, folder_name)
    os.makedirs(folder_log_dir, exist_ok=True)

    # File name includes batch number but stays in the main folder
    timestamped_file = os.path.join(folder_log_dir, f"processed_{folder_name}_{RUN_TIMESTAMP}_batch{batch_num + 1}.csv")
    file_exists = os.path.exists(timestamped_file)

    with open(timestamped_file, "a", newline='', encoding='utf-8') as f:
        writer = csv.writer(f)
        if not file_exists:
            writer.writerow([
                "image-file-name", "original-size", "isBackedUp", "isCompressed",
                "compressed-size", "file-original-created-datetime", "modified-datetime", "isProcessed"
            ])
        writer.writerow(row)


def process_folder(path, folder_name,is_backup=True):
    BATCH_SIZE = 50000
    folder_log_dir = os.path.join(LOG_ROOT, folder_name)
    os.makedirs(folder_log_dir, exist_ok=True)

    existing_files = get_all_processed_files(folder_log_dir)

    files = []
    for root, _, filenames in os.walk(path):
        for name in filenames:
            if name.lower().endswith(('jpg', 'jpeg', 'png')) and name not in existing_files:
                fpath = os.path.join(root, name)
                ctime = os.path.getctime(fpath)
                files.append((fpath, ctime))

    files.sort(key=lambda x: x[1])  # Sort by creation time
    total_files = len(files)
    num_batches = (total_files + BATCH_SIZE - 1) // BATCH_SIZE  # Ceiling division

    try:
        print("[INFO] Connecting to SFTP server (once per folder)...") # need to add if condition to initialize sftp ssh
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(
            hostname=SFTP_CONFIG["host"],
            port=SFTP_CONFIG.get("port", 22),
            username=SFTP_CONFIG["username"],
            password=SFTP_CONFIG["password"]
       )
        print("[SUCCESS] SSH connection established")
        sftp = ssh.open_sftp()
        print("[SUCCESS] SFTP session started")

        for batch_num in range(num_batches):
            batch_files = files[batch_num * BATCH_SIZE: (batch_num + 1) * BATCH_SIZE]
            batch_suffix = f"{RUN_TIMESTAMP}_batch{batch_num + 1}"

            success_log = os.path.join(folder_log_dir, f"success_{RUN_TIMESTAMP}_batch{batch_num + 1}.log")
            failure_log = os.path.join(folder_log_dir, f"failure_{RUN_TIMESTAMP}_batch{batch_num + 1}.log")
            error_log = os.path.join(folder_log_dir, f"error_{RUN_TIMESTAMP}_batch{batch_num + 1}.log")

            for file_path, ctime in batch_files:
                file_name = os.path.basename(file_path)
                created_str = datetime.fromtimestamp(ctime).strftime('%Y-%m-%d %H:%M:%S')
                mod_time = datetime.fromtimestamp(os.path.getmtime(file_path)).strftime('%Y-%m-%d %H:%M:%S')

                orig_file = os.path.join(path, file_name)
                output_file = os.path.join(path, file_name)  # overwrite
                
                # Backup to batch-specific folder
                backup_subfolder = f"{folder_name}/{batch_suffix}"
                backed_up, backup_err = sftp_backup_file(orig_file, backup_subfolder, file_name, sftp)

                if not backed_up:
                    log(f"FAIL: Backup failed for {file_name}", failure_log)
                    row = [file_name, 0, False, False, 0, created_str, mod_time, False]
                    write_to_timestamped_processed(folder_name, row, batch_num)
                    continue

                # Compress image
                compressed, orig_size, comp_size = compress_image(file_path, error_log)
                is_processed = backed_up and (compressed or orig_size < 300_000)

                log(f"SUCCESS: {file_name} | Backup: {backed_up} | Compressed: {compressed} | Size: {orig_size//1024}KB -> {comp_size//1024}KB", success_log)
                row = [file_name, orig_size, backed_up, compressed, comp_size, created_str, mod_time, is_processed]
                write_to_timestamped_processed(folder_name, row, batch_num)
    
        sftp.close()
        ssh.close()
        print("[INFO] SFTP session closed")

    except Exception as e:
        print(f"[ERROR] Failed to establish or close SFTP connection: {e}")

def process_delta_files(path, folder_name, is_backup=False):
    BATCH_SIZE = 50000
    folder_log_dir = os.path.join(LOG_ROOT, folder_name)
    os.makedirs(folder_log_dir, exist_ok=True)
    delta_files = os.path.join(folder_log_dir, f"deltafiles_{RUN_TIMESTAMP}.csv")

    # ✅ Call function and get DataFrame directly
    df = get_files_with_same_created_and_modified(path, output_csv=delta_files)

    # ✅ Check if DataFrame is empty before proceeding
    if df.empty:
        print(f"[INFO] No new delta files found for {folder_name}, skipping processing.")
        return

    files = []
    for _, row in df.iterrows():
        full_path = row["FullName"]
        if full_path.lower().endswith(('jpg', 'jpeg', 'png')):
            ctime = os.path.getctime(full_path)
            files.append((full_path, ctime))

    if not files:
        print(f"[INFO] No image files found in delta for {folder_name}.")
        return

    files.sort(key=lambda x: x[1])  # Sort by creation time
    total_files = len(files)
    num_batches = (total_files + BATCH_SIZE - 1) // BATCH_SIZE  # Ceiling division

    try:
        print("[INFO] Connecting to SFTP server (once per folder)...")
        ssh = paramiko.SSHClient()
        ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        ssh.connect(
            hostname=SFTP_CONFIG["host"],
            port=SFTP_CONFIG.get("port", 22),
            username=SFTP_CONFIG["username"],
            password=SFTP_CONFIG["password"]
        )
        print("[SUCCESS] SSH connection established")
        sftp = ssh.open_sftp()
        print("[SUCCESS] SFTP session started")
        
        for batch_num in range(num_batches):
            batch_files = files[batch_num * BATCH_SIZE: (batch_num + 1) * BATCH_SIZE]
            batch_suffix = f"{RUN_TIMESTAMP}_batch{batch_num + 1}"

            success_log = os.path.join(folder_log_dir, f"success_{RUN_TIMESTAMP}_batch{batch_num + 1}.log")
            failure_log = os.path.join(folder_log_dir, f"failure_{RUN_TIMESTAMP}_batch{batch_num + 1}.log")
            error_log = os.path.join(folder_log_dir, f"error_{RUN_TIMESTAMP}_batch{batch_num + 1}.log")

            for file_path, ctime in batch_files:
                file_name = os.path.basename(file_path)
                created_str = datetime.fromtimestamp(ctime).strftime('%Y-%m-%d %H:%M:%S')
                mod_time = datetime.fromtimestamp(os.path.getmtime(file_path)).strftime('%Y-%m-%d %H:%M:%S')

                compressed, orig_size, comp_size = compress_image(file_path, error_log)
                is_processed = compressed or orig_size < 300_000

                log(f"SUCCESS: {file_name} | Backup: 'NA'  |   Compressed: {compressed} | Size: {orig_size//1024}KB -> {comp_size//1024}KB", success_log)
                row = [file_name, orig_size, 'NA', compressed, comp_size, created_str, mod_time, is_processed]
                write_to_timestamped_processed(folder_name, row, batch_num)
    
        sftp.close()
        ssh.close()
        print("[INFO] SFTP session closed")

    except Exception as e:
        print(f"[ERROR] Failed to establish or close SFTP connection: {e}")
                       
def process_folders(csv_path,is_backup=False):
    df = pd.read_csv(csv_path)
    for _, row in df.iterrows():
        path, folder_name = row["path"], row["folder"]
        print(f"path and folder_name: {path} {folder_name}")
        if is_backup==True:
            process_folder(path, folder_name,is_backup=True)
        else:
            process_delta_files(path, folder_name,is_backup=False)
            
            
def get_files_with_same_created_and_modified(folder_path ,output_csv, tolerance_seconds=60):
    """
    Finds files where creation time and last modified time are within tolerance (default 1 second)
    using PowerShell for maximum performance.
    Returns a pandas DataFrame (or empty DataFrame if no results).
    """
    os.makedirs(os.path.dirname(output_csv), exist_ok=True)
    
    #Build PowerShell script with tolerance
    powershell_script = (
        f'Get-ChildItem -Path "{folder_path}"  -Recurse | '
        f'Where-Object {{ ([math]::Abs(($_.CreationTime - $_.LastWriteTime).TotalSeconds) -lt {tolerance_seconds}) -and ($_.Length -gt 307200) }} | '
        'Select-Object FullName, CreationTime, LastWriteTime, @{Name="SizeKB";Expression={[math]::Round($_.Length / 1KB, 2)}} | '
        f'Export-Csv "{output_csv}" -NoTypeInformation'
    )

    print("🔧 Running PowerShell command:\n", powershell_script)

    try:
        subprocess.run(["powershell", "-Command", powershell_script], check=True, capture_output=True)
        print(f"✅ PowerShell completed. Results saved to: {output_csv}")

        if not os.path.exists(output_csv) or os.path.getsize(output_csv) == 0:
            print("⚠️ No files found with same CreationTime and LastWriteTime (within tolerance).")
            return pd.DataFrame()

        return pd.read_csv(output_csv)

    except subprocess.CalledProcessError as e:
        print(f"❌ Error running PowerShell: {e.stderr.decode('utf-8')}")
        return pd.DataFrame()
    except pd.errors.EmptyDataError:
        print("⚠️ CSV is empty or contains no columns.")
        return pd.DataFrame()

if __name__ == "__main__":
    folders_to_process_csv
    process_folders(folders_to_process_csv, is_backup=False)
    print(f"\n Tool finished processing :  {folders_to_process_csv}")        
  
    
    