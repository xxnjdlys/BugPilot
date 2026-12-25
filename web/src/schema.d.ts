export interface paths {
    "/api/agents": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Agent Settings */
        get: operations["agent_settings_api_agents_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        /** Update Agents */
        patch: operations["update_agents_api_agents_patch"];
        trace?: never;
    };
    "/api/attachments/{aid}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Attachment */
        get: operations["attachment_api_attachments__aid__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/login": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Login */
        post: operations["login_api_login_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/logout": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Logout */
        post: operations["logout_api_logout_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/me": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Me */
        get: operations["me_api_me_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/me/wecom": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Me Wecom */
        get: operations["me_wecom_api_me_wecom_get"];
        put?: never;
        post?: never;
        /** Unbind Me Wecom */
        delete: operations["unbind_me_wecom_api_me_wecom_delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/me/wecom/bind/start": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Start Me Wecom Bind */
        post: operations["start_me_wecom_bind_api_me_wecom_bind_start_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/me/wecom/bind/{bind_id}/poll": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Poll Me Wecom Bind */
        post: operations["poll_me_wecom_bind_api_me_wecom_bind__bind_id__poll_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/me/wecom/bind/{bind_id}/verify": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Verify Me Wecom Bind */
        post: operations["verify_me_wecom_bind_api_me_wecom_bind__bind_id__verify_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/me/wecom/bot-qr": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Me Bot Qr */
        get: operations["me_bot_qr_api_me_wecom_bot_qr_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/me/wecom/test": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Test Me Wecom */
        post: operations["test_me_wecom_api_me_wecom_test_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/notify": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        /** Update Notify */
        patch: operations["update_notify_api_notify_patch"];
        trace?: never;
    };
    "/api/notify/bot-qr": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Upload Bot Qr */
        put: operations["upload_bot_qr_api_notify_bot_qr_put"];
        post?: never;
        /** Remove Bot Qr */
        delete: operations["remove_bot_qr_api_notify_bot_qr_delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/notify/mail/test": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Test Mail Notify */
        post: operations["test_mail_notify_api_notify_mail_test_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/notify/status": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Notify Status */
        get: operations["notify_status_api_notify_status_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/notify/wecom/sessions": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Wecom Sessions */
        get: operations["wecom_sessions_api_notify_wecom_sessions_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/notify/wecom/test": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Test Wecom Notify */
        post: operations["test_wecom_notify_api_notify_wecom_test_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/notify/wecom/users": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Search Wecom Users */
        get: operations["search_wecom_users_api_notify_wecom_users_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Projects */
        get: operations["list_projects_api_projects_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Get Project */
        get: operations["get_project_api_projects__pid__get"];
        put?: never;
        post?: never;
        /** Remove Project */
        delete: operations["remove_project_api_projects__pid__delete"];
        options?: never;
        head?: never;
        /** Update Project */
        patch: operations["update_project_api_projects__pid__patch"];
        trace?: never;
    };
    "/api/projects/{pid}/apk": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Package Upload
         * @description Stage one package for a later release. The body streams to disk under a read
         *     transaction, so the write lock is only taken for the check; a package that fails
         *     verification is not kept. Admins only.
         */
        post: operations["package_upload_api_projects__pid__apk_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/apk/{token}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        post?: never;
        /**
         * Package Forget
         * @description Drop a staged upload that will not be published. Admins only.
         */
        delete: operations["package_forget_api_projects__pid__apk__token__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/branches": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Project Branches */
        get: operations["project_branches_api_projects__pid__branches_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/bugs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** List Bugs */
        get: operations["list_bugs_api_projects__pid__bugs_get"];
        put?: never;
        /** Submit */
        post: operations["submit_api_projects__pid__bugs_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/bugs/{number}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Detail */
        get: operations["detail_api_projects__pid__bugs__number__get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/bugs/{number}/attachments": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Upload */
        post: operations["upload_api_projects__pid__bugs__number__attachments_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/bugs/{number}/comments": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Comment */
        post: operations["comment_api_projects__pid__bugs__number__comments_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/bugs/{number}/previews/{run_id}/qr": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Preview Qr
         * @description A ready WeChat preview's QR code: invited members and admins alike, test and prod
         *     builds equally. Only the ready run of this issue, and only an independent regular file.
         */
        get: operations["preview_qr_api_projects__pid__bugs__number__previews__run_id__qr_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/bugs/{number}/transition": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Transition */
        post: operations["transition_api_projects__pid__bugs__number__transition_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/members": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Members */
        get: operations["members_api_projects__pid__members_get"];
        put?: never;
        /** Invite */
        post: operations["invite_api_projects__pid__members_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/members/{uid}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        post?: never;
        /** Revoke */
        delete: operations["revoke_api_projects__pid__members__uid__delete"];
        options?: never;
        head?: never;
        /** Update Member Notify */
        patch: operations["update_member_notify_api_projects__pid__members__uid__patch"];
        trace?: never;
    };
    "/api/projects/{pid}/members/{uid}/code": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Show Code
         * @description 管理员查看成员当前邀请码；旧数据无明文，返回空串提示重置。
         */
        get: operations["show_code_api_projects__pid__members__uid__code_get"];
        put?: never;
        /** Reset Code */
        post: operations["reset_code_api_projects__pid__members__uid__code_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/run": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /** Request Run */
        post: operations["request_run_api_projects__pid__run_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/runs/{run_id}/apk": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Package Download
         * @description A package that is still offered. The session cookie is the only credential, so a
         *     phone that follows the QR code signs in first; byte ranges are served by the file
         *     response.
         */
        get: operations["package_download_api_projects__pid__runs__run_id__apk_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/runs/{run_id}/apk/qr.png": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Package Qr
         * @description A QR code of the issue page that downloads the package: the project's own link
         *     with `?apk=<run>`. Generated on request; it encodes no credential.
         */
        get: operations["package_qr_api_projects__pid__runs__run_id__apk_qr_png_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/runs/{run_id}/log": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Run Log
         * @description The scrubbed tail of one WeChat or Android run's build log, for admins only.
         *     Repair logs stay on the Mac (`bugpilot log`). None means the executor has not
         *     written anything yet.
         */
        get: operations["run_log_api_projects__pid__runs__run_id__log_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/repos": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Repos */
        get: operations["repos_api_repos_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/runs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** History */
        get: operations["history_api_runs_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/scan-schedule": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Scan Schedule */
        get: operations["scan_schedule_api_scan_schedule_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/team/members": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Team Members
         * @description 团队名单只列仍保有项目授权的成员；被移除的身份再次受邀时沿用。
         */
        get: operations["team_members_api_team_members_get"];
        put?: never;
        /** Team Invite */
        post: operations["team_invite_api_team_members_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/team/members/{uid}": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        post?: never;
        /** Team Remove */
        delete: operations["team_remove_api_team_members__uid__delete"];
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/team/members/{uid}/code": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Team Show Code */
        get: operations["team_show_code_api_team_members__uid__code_get"];
        put?: never;
        /** Team Reset Code */
        post: operations["team_reset_code_api_team_members__uid__code_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/team/members/{uid}/projects": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        /** Team Grants */
        put: operations["team_grants_api_team_members__uid__projects_put"];
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
}
export type webhooks = Record<string, never>;
export interface components {
    schemas: {
        /** AgentOption */
        AgentOption: {
            /** Cli */
            cli: string;
            /** Id */
            id: string;
            /** Images */
            images: boolean;
            /** Model */
            model: string;
            /** Provider */
            provider: string;
            /** Ready */
            ready: boolean;
        };
        /** AgentSettings */
        AgentSettings: {
            /** Active */
            active: string;
            /** Favorites */
            favorites: string[];
            /** Interval Minutes */
            interval_minutes: number;
            /** Next Scan At */
            next_scan_at: string;
            /** Options */
            options: components["schemas"]["AgentOption"][];
        };
        /** AgentUpdate */
        AgentUpdate: {
            /** Active */
            active?: string | null;
            /** Favorites */
            favorites?: string[] | null;
            /** Interval Minutes */
            interval_minutes?: number | null;
        };
        /** AndroidPreview */
        AndroidPreview: {
            /**
             * Cert Sha256
             * @default
             */
            cert_sha256?: string;
            /**
             * Download Url
             * @default
             */
            download_url?: string;
            /**
             * Label
             * @default
             */
            label?: string;
            /**
             * Origin
             * @default manual
             * @enum {string}
             */
            origin?: "auto" | "manual";
            /**
             * Package Name
             * @default
             */
            package_name?: string;
            /**
             * Qr Url
             * @default
             */
            qr_url?: string;
            /**
             * Ready At
             * @default
             */
            ready_at?: string;
            /**
             * Sha256
             * @default
             */
            sha256?: string;
            /**
             * Size
             * @default 0
             */
            size?: number;
            /**
             * Source
             * @default build
             * @enum {string}
             */
            source?: "build" | "upload";
            /**
             * Step
             * @default
             */
            step?: string;
            /**
             * Version Code
             * @default 0
             */
            version_code?: number;
            /**
             * Version Name
             * @default
             */
            version_name?: string;
        };
        /** AndroidProject */
        AndroidProject: {
            /**
             * Auto Build
             * @default false
             */
            auto_build?: boolean;
            /**
             * Build Ready
             * @default false
             */
            build_ready?: boolean;
            /**
             * Configured
             * @default false
             */
            configured?: boolean;
            /**
             * Enabled
             * @default false
             */
            enabled?: boolean;
            /**
             * Package Name
             * @default
             */
            package_name?: string;
            /**
             * Reasons
             * @default []
             */
            reasons?: string[];
            /**
             * Restore
             * @default []
             */
            restore?: string[];
            /**
             * Single Repo
             * @default false
             */
            single_repo?: boolean;
            /**
             * Watch
             * @default []
             */
            watch?: string[];
        };
        /**
         * ApkUpload
         * @description 一份已通过校验、等待随发布复测一起附上的安装包。
         */
        ApkUpload: {
            /** Label */
            label: string;
            /** Package Name */
            package_name: string;
            /** Sha256 */
            sha256: string;
            /** Size */
            size: number;
            /** Token */
            token: string;
            /** Version Code */
            version_code: number;
            /** Version Name */
            version_name: string;
        };
        /** Body_upload_api_projects__pid__bugs__number__attachments_post */
        Body_upload_api_projects__pid__bugs__number__attachments_post: {
            /**
             * File
             * Format: binary
             */
            file: Blob;
        };
        /** Body_upload_bot_qr_api_notify_bot_qr_put */
        Body_upload_bot_qr_api_notify_bot_qr_put: {
            /**
             * File
             * Format: binary
             */
            file: Blob;
        };
        /** Bug */
        Bug: {
            /** Created At */
            created_at: string;
            /** Description */
            description: string;
            /** Device */
            device: string;
            /** Expected */
            expected: string;
            /** Module */
            module: string;
            /** Number */
            number: number;
            /**
             * Priority
             * @enum {integer}
             */
            priority: 0 | 1 | 2 | 3;
            /** Project Id */
            project_id: string;
            /** Reporter */
            reporter: string;
            /** Reporter Id */
            reporter_id: number;
            /**
             * Status
             * @enum {string}
             */
            status: "pending" | "fixing" | "modified" | "retest" | "closed" | "more" | "manual";
            /** Steps */
            steps: string;
            /** Test Version */
            test_version: string;
            /** Updated At */
            updated_at: string;
            /** Version */
            version: string;
        };
        /**
         * BuildPreview
         * @description 一个已登记的端在这条问题上的最新运行，以及界面上能做什么。
         */
        BuildPreview: {
            android?: components["schemas"]["AndroidPreview"] | null;
            /**
             * Auto
             * @default false
             */
            auto?: boolean;
            /**
             * Enabled
             * @default false
             */
            enabled?: boolean;
            /**
             * Error
             * @default
             */
            error?: string;
            /**
             * Platform
             * @enum {string}
             */
            platform: "wechat" | "android" | "ios";
            /**
             * Reserved
             * @default false
             */
            reserved?: boolean;
            /** Run Id */
            run_id?: number | null;
            /**
             * Status
             * @default idle
             * @enum {string}
             */
            status?: "idle" | "queued" | "building" | "uploading" | "ready" | "failed" | "stopped";
            wechat?: components["schemas"]["WechatPreview"] | null;
        };
        /** Comment */
        Comment: {
            /** Text */
            text: string;
        };
        /** Detail */
        Detail: {
            bug: components["schemas"]["Bug"];
            /** Events */
            events: components["schemas"]["Event"][];
            preview?: components["schemas"]["Preview"];
            /** Runs */
            runs: components["schemas"]["Run"][];
        };
        /** Event */
        Event: {
            /** Actor */
            actor: string;
            /** Attachment Id */
            attachment_id: number | null;
            /** Created At */
            created_at: string;
            /** Id */
            id: number;
            /** Kind */
            kind: string;
            /** Text */
            text: string;
        };
        /** HTTPValidationError */
        HTTPValidationError: {
            /** Detail */
            detail?: components["schemas"]["ValidationError"][];
        };
        /** Invite */
        Invite: {
            /**
             * Email
             * @default
             */
            email?: string;
            /** Name */
            name: string;
            /**
             * Wecom Name
             * @default
             */
            wecom_name?: string;
            /**
             * Wecom Userid
             * @default
             */
            wecom_userid?: string;
        };
        /** InviteResult */
        InviteResult: {
            /** Access Sync */
            access_sync?: ("synced" | "failed" | "manual") | null;
            /** Code */
            code: string;
        };
        /** Login */
        Login: {
            /** Code */
            code: string;
        };
        /** MainBranch */
        MainBranch: {
            /** Branches */
            branches: string[];
            /** Default */
            default: string;
        };
        /** ManualRun */
        ManualRun: {
            /** Queued */
            queued: boolean;
        };
        /** MeWecomStatus */
        MeWecomStatus: {
            /**
             * Bot Qr Ready
             * @default false
             */
            bot_qr_ready?: boolean;
            /** Bound */
            bound: boolean;
            /** Cli Ready */
            cli_ready: boolean;
            /** Notify Enabled */
            notify_enabled: boolean;
            /**
             * Wecom Name
             * @default
             */
            wecom_name?: string;
        };
        /** MemberNotifyUpdate */
        MemberNotifyUpdate: {
            /**
             * Wecom Name
             * @default
             */
            wecom_name?: string;
            /**
             * Wecom Userid
             * @default
             */
            wecom_userid?: string;
        };
        /** NotifyEventOption */
        NotifyEventOption: {
            /** Code */
            code: string;
            /** Default Target */
            default_target: string;
            /** Label */
            label: string;
        };
        /** NotifyStatus */
        NotifyStatus: {
            /**
             * Admin Wecom Name
             * @default
             */
            admin_wecom_name?: string;
            /**
             * Admin Wecom Userid
             * @default
             */
            admin_wecom_userid?: string;
            /**
             * Auth Detail
             * @default
             */
            auth_detail?: string;
            /**
             * Auth Ready
             * @default false
             */
            auth_ready?: boolean;
            /**
             * Bot Qr Ready
             * @default false
             */
            bot_qr_ready?: boolean;
            /** Cli Ready */
            cli_ready: boolean;
            /**
             * Cli Version
             * @default
             */
            cli_version?: string;
            /** Enabled */
            enabled: boolean;
            /**
             * Events
             * @default []
             */
            events?: components["schemas"]["NotifyEventOption"][];
            /**
             * Failed 24H
             * @default 0
             */
            failed_24h?: number;
            /**
             * Last Error
             * @default
             */
            last_error?: string;
            /**
             * Mail Enabled
             * @default false
             */
            mail_enabled?: boolean;
            /**
             * Mail Failed 24H
             * @default 0
             */
            mail_failed_24h?: number;
            /**
             * Mail Last Error
             * @default
             */
            mail_last_error?: string;
            /**
             * Mail Queued
             * @default 0
             */
            mail_queued?: number;
            /**
             * Mail Sent 24H
             * @default 0
             */
            mail_sent_24h?: number;
            /**
             * Queued
             * @default 0
             */
            queued?: number;
            /**
             * Sent 24H
             * @default 0
             */
            sent_24h?: number;
        };
        /** NotifyTestRequest */
        NotifyTestRequest: {
            /** Chat Id */
            chat_id: string;
            /**
             * Label
             * @default
             */
            label?: string;
        };
        /** NotifyTestResult */
        NotifyTestResult: {
            /**
             * Detail
             * @default
             */
            detail?: string;
            /** Ok */
            ok: boolean;
        };
        /** NotifyUpdate */
        NotifyUpdate: {
            /** Admin Wecom Name */
            admin_wecom_name?: string | null;
            /** Admin Wecom Userid */
            admin_wecom_userid?: string | null;
            /** Enabled */
            enabled?: boolean | null;
            /** Mail Enabled */
            mail_enabled?: boolean | null;
        };
        /** Preview */
        Preview: {
            /** Acceptance Platform */
            acceptance_platform?: ("release" | "wechat" | "android" | "ios" | "web" | "static") | null;
            /** Acceptance Run Id */
            acceptance_run_id?: number | null;
            /**
             * Auto Merge
             * @default false
             */
            auto_merge?: boolean;
            /**
             * Branch
             * @default
             */
            branch?: string;
            /**
             * Commit
             * @default
             */
            commit?: string;
            /**
             * Enabled
             * @default false
             */
            enabled?: boolean;
            /**
             * Error
             * @default
             */
            error?: string;
            /**
             * Kind
             * @default web
             * @enum {string}
             */
            kind?: "web" | "static";
            /**
             * Login Code
             * @default
             */
            login_code?: string;
            /**
             * Merge On Close
             * @default false
             */
            merge_on_close?: boolean;
            /** Platforms */
            platforms?: components["schemas"]["BuildPreview"][];
            /** Repair Run Id */
            repair_run_id?: number | null;
            /** Run Id */
            run_id?: number | null;
            /**
             * Status
             * @default idle
             * @enum {string}
             */
            status?: "idle" | "starting" | "ready" | "failed" | "stopped";
            /**
             * Target Branch
             * @default
             */
            target_branch?: string;
            /**
             * Url
             * @default
             */
            url?: string;
        };
        /** Project */
        Project: {
            /**
             * Access
             * @enum {string}
             */
            access: "lan" | "both";
            android?: components["schemas"]["AndroidProject"] | null;
            /**
             * Auto Merge
             * @default false
             */
            auto_merge?: boolean;
            /** Blockers */
            blockers: string[];
            /** Counts */
            counts: {
                [key: string]: number;
            };
            /** Enabled */
            enabled: boolean;
            /** Id */
            id: string;
            /** Lan Url */
            lan_url?: string | null;
            /**
             * Main Branch
             * @default
             */
            main_branch?: string;
            /** Name */
            name: string;
            /** Notify Events */
            notify_events?: string[] | null;
            /** Repos */
            repos: components["schemas"]["Repo"][];
            /**
             * Unverified
             * @default []
             */
            unverified?: string[];
            /** Url */
            url: string;
            wechat?: components["schemas"]["WechatProject"] | null;
            /**
             * Wecom Chat Name
             * @default
             */
            wecom_chat_name?: string;
            /**
             * Wecom Chatid
             * @default
             */
            wecom_chatid?: string;
        };
        /** Repo */
        Repo: {
            /** Blockers */
            blockers: string[];
            /** Branch */
            branch: string;
            /** Checks */
            checks: string[];
            /** Guide Dir */
            guide_dir?: string | null;
            /** Guides */
            guides: string[];
            /** Managers */
            managers: string[];
            /** Name */
            name: string;
            /** Path */
            path: string;
            /** Stack */
            stack: string;
            /**
             * Unverified
             * @default []
             */
            unverified?: string[];
            /**
             * Verify
             * @default checks
             * @enum {string}
             */
            verify?: "checks" | "agent";
        };
        /** Run */
        Run: {
            /** Analysis */
            analysis: string;
            /**
             * Apk
             * @default false
             */
            apk?: boolean;
            /** Branch */
            branch: string;
            /** Commits */
            commits: string[];
            /** Error */
            error: string;
            /** Finished At */
            finished_at: string;
            /** Id */
            id: number;
            /** Number */
            number: number;
            /**
             * Platform
             * @default
             */
            platform?: string;
            /** Project Id */
            project_id: string;
            /** Result */
            result: string;
            /** Stage */
            stage: string;
            /** Started At */
            started_at: string;
            /** Summary */
            summary: string;
            /** Tests */
            tests: string[];
        };
        /** ScanSchedule */
        ScanSchedule: {
            /** Next Scan At */
            next_scan_at: string;
            /**
             * Running
             * @default false
             */
            running?: boolean;
            /** Server Time */
            server_time: string;
        };
        /** Settings */
        Settings: {
            /** Access */
            access?: ("lan" | "both") | null;
            /** Android Auto Build */
            android_auto_build?: boolean | null;
            /** Android Enabled */
            android_enabled?: boolean | null;
            /** Auto Merge */
            auto_merge?: boolean | null;
            /** Enabled */
            enabled?: boolean | null;
            /** Main Branch */
            main_branch?: string | null;
            /** Model Data Paths */
            model_data_paths?: string[] | null;
            /** Notify Events */
            notify_events?: string[] | null;
            /** Repo Paths */
            repo_paths?: string[] | null;
            /** Shared Repos */
            shared_repos?: {
                [key: string]: string[];
            } | null;
            /** Wechat Auto Preview */
            wechat_auto_preview?: boolean | null;
            /** Wechat Enabled */
            wechat_enabled?: boolean | null;
            /** Wecom Chat Name */
            wecom_chat_name?: string | null;
            /** Wecom Chatid */
            wecom_chatid?: string | null;
        };
        /** Submission */
        Submission: {
            /** Description */
            description: string;
            /**
             * Device
             * @default
             */
            device?: string;
            /**
             * Expected
             * @default
             */
            expected?: string;
            /**
             * Module
             * @default
             */
            module?: string;
            /**
             * Priority
             * @default 2
             * @enum {integer}
             */
            priority?: 0 | 1 | 2 | 3;
            /**
             * Steps
             * @default
             */
            steps?: string;
            /**
             * Version
             * @default
             */
            version?: string;
        };
        /** TeamGrants */
        TeamGrants: {
            /** Projects */
            projects: string[];
        };
        /** TeamInvite */
        TeamInvite: {
            /**
             * Email
             * @default
             */
            email?: string;
            /** Name */
            name: string;
            /** Projects */
            projects: string[];
        };
        /** TeamMember */
        TeamMember: {
            /** Admin */
            admin: boolean;
            /** Email */
            email: string;
            /** Id */
            id: number;
            /** Name */
            name: string;
            /**
             * Preview
             * @default false
             */
            preview?: boolean;
            /** Projects */
            projects: string[];
            /**
             * Wecom Name
             * @default
             */
            wecom_name?: string;
            /**
             * Wecom Userid
             * @default
             */
            wecom_userid?: string;
        };
        /** Transition */
        Transition: {
            /**
             * Action
             * @enum {string}
             */
            action: "release" | "close" | "reopen" | "retry" | "manual" | "more" | "start_preview" | "stop_preview" | "refresh_qr";
            /**
             * Apk
             * @default
             */
            apk?: string;
            /** Expected Run Id */
            expected_run_id?: number | null;
            /** Platform */
            platform?: ("wechat" | "android" | "ios") | null;
            /** Target */
            target?: ("test" | "prod") | null;
            /**
             * Text
             * @default
             */
            text?: string;
            /**
             * Version
             * @default
             */
            version?: string;
        };
        /** User */
        User: {
            /** Admin */
            admin: boolean;
            /** Email */
            email: string;
            /** Id */
            id: number;
            /** Name */
            name: string;
            /**
             * Preview
             * @default false
             */
            preview?: boolean;
            /**
             * Wecom Name
             * @default
             */
            wecom_name?: string;
            /**
             * Wecom Userid
             * @default
             */
            wecom_userid?: string;
        };
        /** ValidationError */
        ValidationError: {
            /** Context */
            ctx?: Record<string, never>;
            /** Input */
            input?: unknown;
            /** Location */
            loc: (string | number)[];
            /** Message */
            msg: string;
            /** Error Type */
            type: string;
        };
        /** WechatPreview */
        WechatPreview: {
            /**
             * Appid
             * @default
             */
            appid?: string;
            /**
             * Auto Preview
             * @default false
             */
            auto_preview?: boolean;
            /**
             * Can Refresh
             * @default false
             */
            can_refresh?: boolean;
            /**
             * Origin
             * @default manual
             * @enum {string}
             */
            origin?: "auto" | "manual";
            /**
             * Placeholder
             * @default false
             */
            placeholder?: boolean;
            /**
             * Qr Count
             * @default 0
             */
            qr_count?: number;
            /**
             * Qr Error
             * @default
             */
            qr_error?: string;
            /**
             * Qr Generated At
             * @default
             */
            qr_generated_at?: string;
            /**
             * Qr Refresh Requested At
             * @default
             */
            qr_refresh_requested_at?: string;
            /**
             * Qr Refreshing
             * @default false
             */
            qr_refreshing?: boolean;
            /**
             * Qr Url
             * @default
             */
            qr_url?: string;
            /**
             * Robot
             * @default 0
             */
            robot?: number;
            /**
             * Target
             * @default test
             * @enum {string}
             */
            target?: "test" | "prod";
            /**
             * Targets
             * @default [
             *       "test"
             *     ]
             */
            targets?: ("test" | "prod")[];
        };
        /** WechatProject */
        WechatProject: {
            /**
             * Auto Preview
             * @default false
             */
            auto_preview?: boolean;
            /**
             * Build Network
             * @default none
             * @enum {string}
             */
            build_network?: "none" | "https";
            /**
             * Configured
             * @default false
             */
            configured?: boolean;
            /**
             * Enabled
             * @default false
             */
            enabled?: boolean;
            /**
             * Key Ready
             * @default false
             */
            key_ready?: boolean;
            /**
             * Node Fallback
             * @default
             */
            node_fallback?: string;
            /**
             * Node Ready
             * @default false
             */
            node_ready?: boolean;
            /**
             * Placeholder
             * @default false
             */
            placeholder?: boolean;
            /**
             * Prod Appid
             * @default
             */
            prod_appid?: string;
            /**
             * Prod Dist
             * @default
             */
            prod_dist?: string;
            /**
             * Prod Script
             * @default
             */
            prod_script?: string;
            /**
             * Project Dir
             * @default
             */
            project_dir?: string;
            /**
             * Reasons
             * @default []
             */
            reasons?: string[];
            /**
             * Restore
             * @default []
             */
            restore?: string[];
            /**
             * Robot
             * @default 30
             */
            robot?: number;
            /**
             * Robots
             * @default 1-30
             */
            robots?: string;
            /**
             * Single Repo
             * @default false
             */
            single_repo?: boolean;
            /**
             * Test Appid
             * @default
             */
            test_appid?: string;
            /**
             * Test Dist
             * @default
             */
            test_dist?: string;
            /**
             * Test Script
             * @default
             */
            test_script?: string;
            /**
             * Tool Ready
             * @default false
             */
            tool_ready?: boolean;
            /**
             * Watch
             * @default []
             */
            watch?: string[];
        };
        /** WecomBindPoll */
        WecomBindPoll: {
            /**
             * Candidate Name
             * @default
             */
            candidate_name?: string;
            /**
             * Detail
             * @default
             */
            detail?: string;
            /**
             * Status
             * @enum {string}
             */
            status: "waiting" | "code_sent" | "verified" | "expired";
        };
        /** WecomBindResult */
        WecomBindResult: {
            /** Bound */
            bound: boolean;
            /**
             * Detail
             * @default
             */
            detail?: string;
            /**
             * Wecom Name
             * @default
             */
            wecom_name?: string;
        };
        /** WecomBindStart */
        WecomBindStart: {
            /** Bind Id */
            bind_id: string;
            /**
             * Bot Qr Ready
             * @default false
             */
            bot_qr_ready?: boolean;
            /** Expires At */
            expires_at: string;
        };
        /** WecomBindVerify */
        WecomBindVerify: {
            /** Code */
            code: string;
        };
        /** WecomSession */
        WecomSession: {
            /** Chat Id */
            chat_id: string;
            /** Chat Name */
            chat_name: string;
            /**
             * Chat Type
             * @default
             */
            chat_type?: string;
            /**
             * Last Msg Time
             * @default
             */
            last_msg_time?: string;
        };
        /** WecomUser */
        WecomUser: {
            /**
             * Alias
             * @default
             */
            alias?: string;
            /**
             * Departments
             * @default []
             */
            departments?: string[];
            /**
             * Email
             * @default
             */
            email?: string;
            /** Name */
            name: string;
            /** Userid */
            userid: string;
        };
    };
    responses: never;
    parameters: never;
    requestBodies: never;
    headers: never;
    pathItems: never;
}
export type $defs = Record<string, never>;
export interface operations {
    agent_settings_api_agents_get: {
        parameters: {
            query?: {
                refresh?: number;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AgentSettings"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    update_agents_api_agents_patch: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["AgentUpdate"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["AgentSettings"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    attachment_api_attachments__aid__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                aid: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    login_api_login_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["Login"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["User"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    logout_api_logout_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
        };
    };
    me_api_me_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    /** @description 仅本机首次创建管理员时返回 */
                    "X-BugPilot-First-Run"?: string;
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["User"] | null;
                };
            };
        };
    };
    me_wecom_api_me_wecom_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MeWecomStatus"];
                };
            };
        };
    };
    unbind_me_wecom_api_me_wecom_delete: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MeWecomStatus"];
                };
            };
        };
    };
    start_me_wecom_bind_api_me_wecom_bind_start_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WecomBindStart"];
                };
            };
        };
    };
    poll_me_wecom_bind_api_me_wecom_bind__bind_id__poll_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                bind_id: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WecomBindPoll"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    verify_me_wecom_bind_api_me_wecom_bind__bind_id__verify_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                bind_id: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["WecomBindVerify"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WecomBindResult"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    me_bot_qr_api_me_wecom_bot_qr_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content?: never;
            };
        };
    };
    test_me_wecom_api_me_wecom_test_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["NotifyTestResult"];
                };
            };
        };
    };
    update_notify_api_notify_patch: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["NotifyUpdate"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["NotifyStatus"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    upload_bot_qr_api_notify_bot_qr_put: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "multipart/form-data": components["schemas"]["Body_upload_bot_qr_api_notify_bot_qr_put"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["NotifyStatus"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    remove_bot_qr_api_notify_bot_qr_delete: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["NotifyStatus"];
                };
            };
        };
    };
    test_mail_notify_api_notify_mail_test_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["NotifyTestResult"];
                };
            };
        };
    };
    notify_status_api_notify_status_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["NotifyStatus"];
                };
            };
        };
    };
    wecom_sessions_api_notify_wecom_sessions_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WecomSession"][];
                };
            };
        };
    };
    test_wecom_notify_api_notify_wecom_test_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["NotifyTestRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["NotifyTestResult"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    search_wecom_users_api_notify_wecom_users_get: {
        parameters: {
            query: {
                q: string;
            };
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["WecomUser"][];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_projects_api_projects_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Project"][];
                };
            };
        };
    };
    get_project_api_projects__pid__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Project"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    remove_project_api_projects__pid__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    update_project_api_projects__pid__patch: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["Settings"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Project"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    package_upload_api_projects__pid__apk_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ApkUpload"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    package_forget_api_projects__pid__apk__token__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                token: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: boolean;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    project_branches_api_projects__pid__branches_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["MainBranch"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    list_bugs_api_projects__pid__bugs_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Bug"][];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    submit_api_projects__pid__bugs_post: {
        parameters: {
            query?: {
                uploading?: boolean;
            };
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["Submission"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Bug"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    detail_api_projects__pid__bugs__number__get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                number: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Detail"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    upload_api_projects__pid__bugs__number__attachments_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                number: number;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "multipart/form-data": components["schemas"]["Body_upload_api_projects__pid__bugs__number__attachments_post"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: number;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    comment_api_projects__pid__bugs__number__comments_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                number: number;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["Comment"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    preview_qr_api_projects__pid__bugs__number__previews__run_id__qr_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                number: number;
                run_id: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    transition_api_projects__pid__bugs__number__transition_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                number: number;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["Transition"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Bug"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    members_api_projects__pid__members_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["User"][];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    invite_api_projects__pid__members_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["Invite"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["InviteResult"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    revoke_api_projects__pid__members__uid__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                uid: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    update_member_notify_api_projects__pid__members__uid__patch: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                uid: number;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["MemberNotifyUpdate"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["User"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    show_code_api_projects__pid__members__uid__code_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                uid: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: string;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    reset_code_api_projects__pid__members__uid__code_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                uid: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: string;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    request_run_api_projects__pid__run_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            202: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ManualRun"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    package_download_api_projects__pid__runs__run_id__apk_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                run_id: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    package_qr_api_projects__pid__runs__run_id__apk_qr_png_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                run_id: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    run_log_api_projects__pid__runs__run_id__log_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                run_id: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: string | null;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    repos_api_repos_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Repo"][];
                };
            };
        };
    };
    history_api_runs_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["Run"][];
                };
            };
        };
    };
    scan_schedule_api_scan_schedule_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ScanSchedule"];
                };
            };
        };
    };
    team_members_api_team_members_get: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["TeamMember"][];
                };
            };
        };
    };
    team_invite_api_team_members_post: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["TeamInvite"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["InviteResult"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    team_remove_api_team_members__uid__delete: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                uid: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": unknown;
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    team_show_code_api_team_members__uid__code_get: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                uid: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: string;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    team_reset_code_api_team_members__uid__code_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                uid: number;
            };
            cookie?: never;
        };
        requestBody?: never;
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": {
                        [key: string]: string;
                    };
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
    team_grants_api_team_members__uid__projects_put: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                uid: number;
            };
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["TeamGrants"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["TeamMember"];
                };
            };
            /** @description Validation Error */
            422: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["HTTPValidationError"];
                };
            };
        };
    };
}
