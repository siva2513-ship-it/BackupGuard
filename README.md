# BackupGuard

**Finds backups that are silently damaged, and shows you where.**

A backup can rot while its name, size and timestamp still look right. BackupGuard signs a manifest of every file it backs up, then reads the stored bytes again and compares them. Its web app runs on your own computer and draws the result: which chunk is damaged, and which byte and bit changed.

Silent-Corruption Backup Verifier, Gold track, DevOps in Creator Workflows hackathon. Team Hustlrs, ABH26-CLD-G14.

## What you can see

- **Chunk map**: every chunk of a file, with the damaged ones marked
- **Byte and bit view**: the original next to the damaged copy
- **Side-by-side verdicts**: a timestamp check next to BackupGuard's full check (called L3)
- **Data flow**, edge cases, stress tests and benchmarks

Everything works offline with local storage. To use the cloud as well, connect your own AWS S3 bucket.

## 1. Install and start

You need [Git](https://git-scm.com) and [Python 3.11 or newer](https://www.python.org/downloads/).

```
git clone -b feature/backupguard-lab https://github.com/siva2513-ship-it/BackupGuard.git
cd BackupGuard
```

**Windows:** double-click `BackupGuard.cmd`. If packages are missing, it offers to install them.

**Or in a terminal:**

```
python -m pip install -r requirements.txt
python -m backupguard.lab
```

The app opens at http://127.0.0.1:5000 and only listens on your computer. Press Ctrl+C in the terminal to stop it. It was built and tested on Windows.

## 2. Try it without AWS

1. Open **BackupGuard Lab** and press **Generate files**.
2. Keep **Local storage** and press **Create backup**.
3. Choose a type of damage and press **Inject damage**.
4. Press **Run timestamp check**, then **Run L3 verification**.
5. Press **Inspect damage** to see the changed byte and bit.

**Present** turns the same page into guided steps for a projector.

## 3. Connect your own S3 bucket

You need an AWS account. AWS may charge for storage, requests and downloads. In the commands below, replace `YOUR-BUCKET` with a name nobody else uses, and `ap-south-1` with your region.

### Create the bucket

In the [S3 console](https://console.aws.amazon.com/s3/), choose **Create bucket** and set:

| Setting | Value |
|---|---|
| Block all public access | On |
| Bucket Versioning | **Enable** (BackupGuard refuses a bucket without it) |
| Default encryption | SSE-S3 |

Or use the [AWS CLI](https://aws.amazon.com/cli/), signed in as a user who may create buckets:

```
aws s3api create-bucket --bucket YOUR-BUCKET --region ap-south-1 --create-bucket-configuration LocationConstraint=ap-south-1
aws s3api put-bucket-versioning --bucket YOUR-BUCKET --versioning-configuration Status=Enabled
```

For `us-east-1`, leave out `--create-bucket-configuration` and its value. New buckets block public access and use SSE-S3 by default.

### Give BackupGuard limited access

In the [IAM console](https://console.aws.amazon.com/iam/), create a policy with this JSON, then a user with only that policy. It does not allow deleting objects.

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {
      "Sid": "LookAtTheBucket",
      "Effect": "Allow",
      "Action": [
        "s3:ListBucket",
        "s3:ListBucketVersions",
        "s3:ListBucketMultipartUploads",
        "s3:GetBucketVersioning",
        "s3:GetEncryptionConfiguration",
        "s3:GetBucketPublicAccessBlock"
      ],
      "Resource": "arn:aws:s3:::YOUR-BUCKET"
    },
    {
      "Sid": "ReadAndAddBackups",
      "Effect": "Allow",
      "Action": [
        "s3:GetObject",
        "s3:GetObjectVersion",
        "s3:PutObject",
        "s3:AbortMultipartUpload"
      ],
      "Resource": "arn:aws:s3:::YOUR-BUCKET/backups/*"
    }
  ]
}
```

### Save the credentials on your computer

Create an access key for that user, install the AWS CLI if you have not yet, and run:

```
aws configure --profile backupguard
```

Enter the access key, the secret key and your region. The AWS CLI keeps them in your user folder. **Never put them in this project, in the app or on GitHub.** The app has no field for them.

### Link the bucket to the app

1. Open **Storage Connections**.
2. Enter your bucket name only, without `s3://` or a web address. Enter your region, and `backupguard` as the AWS profile.
3. Press **Save**, then **Test connection**. The test uploads nothing.

You should see *connected* and Versioning *Enabled*. *Write objects* stays `NOT_TESTED`, because testing it would mean uploading something.

### Visualize a backup in your bucket

1. In **BackupGuard Lab**, generate a small set of files.
2. Choose **AWS S3**, or **Local storage and AWS S3** to compare the two.
3. Press **Create backup**, and confirm the upload.
4. Inject damage, run both checks and inspect the result, as in part 2.

To back up your own files, add them under **Datasets**, back them up under **Backups**, and check them in the **Verification Center**. **Chunk Explorer** then shows their chunks.

BackupGuard never deletes from S3. Lab experiments leave objects under `backups/lab-…`, which you can delete in the S3 console. In a versioned bucket, delete all their versions too, or they are still billed.

## If something goes wrong

| Message | What to do |
|---|---|
| No AWS credentials were found | Run `aws configure --profile backupguard` and enter that profile in the app |
| This AWS profile does not exist | Check the spelling; `aws configure list-profiles` shows the names |
| `PERMISSION_DENIED` | Check the policy, and the bucket name in both `Resource` lines |
| This bucket does not exist | Enter only the name, and check its spelling |
| Does not have versioning enabled | Enable Bucket Versioning in the bucket's **Properties** |
| Something already answers at port 5000 | Use the window that is already open, or set `LAB_PORT` to another number |

## Good to know

- BackupGuard finds and explains damage. It does not repair or restore files yet.
- A full check of an S3 backup downloads all of it.
- The signing key is in `%LOCALAPPDATA%\BackupGuard\.env`. Keep a private copy: without it, your backups cannot be checked.

## Tests

```
python -m pytest
```

They use a mocked S3, so they need no AWS account and cost nothing.

## More documentation

- [USER_GUIDE.md](USER_GUIDE.md): every page of the app, and its limitations
- [PRD.md](PRD.md): goals and scope
- [SRS.md](SRS.md): requirements and acceptance criteria
- [MVP.md](MVP.md): build plan
- [LAB_PLAN.md](LAB_PLAN.md): design and results of the Lab
- [BUILD_STATUS.md](BUILD_STATUS.md): what is built
- [actual_Problem_Statement.md](actual_Problem_Statement.md): the official problem statement
