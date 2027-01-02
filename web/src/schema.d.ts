export interface paths {
    "/api/agent-plugin": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Agent Plugin Info
         * @description Return Agent Plugin / MCP endpoint metadata for the current entry.
         */
        get: operations["agent_plugin_info_api_agent_plugin_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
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
    "/api/bugs": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Bug Page */
        get: operations["bug_page_api_bugs_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/lan-cert": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Lan Cert Info
         * @description Return public LAN root CA metadata and setup guide URLs for logged-in LAN users.
         */
        get: operations["lan_cert_info_api_lan_cert_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/lan-cert/qr.png": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Lan Cert Qr
         * @description QR code pointing to the LAN root CA setup guide (`https://<lan_ip>:<port>/cert`).
         */
        get: operations["lan_cert_qr_api_lan_cert_qr_png_get"];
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
        /** Update Me */
        patch: operations["update_me_api_me_patch"];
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
         * @description Stage one APK for a later release after offline sandbox verification. Admins only.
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
    "/api/projects/{pid}/bugs/{number}/merge-conflict": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Merge Conflict */
        get: operations["merge_conflict_api_projects__pid__bugs__number__merge_conflict_get"];
        put?: never;
        post?: never;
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
    "/api/projects/{pid}/description-assist": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Description Provider
         * @description Only disclose the draft recipient to project members, never the Agents catalogue.
         */
        get: operations["description_provider_api_projects__pid__description_assist_get"];
        put?: never;
        /** Assist Description */
        post: operations["assist_description_api_projects__pid__description_assist_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/ipa": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Ipa Upload
         * @description Stage one signed `.ipa` for a later release after offline sandbox verification. Admins only.
         */
        post: operations["ipa_upload_api_projects__pid__ipa_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/ipa/{token}": {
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
         * Ipa Forget
         * @description Drop a staged `.ipa` upload that will not be published. Admins only.
         */
        delete: operations["ipa_forget_api_projects__pid__ipa__token__delete"];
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
    "/api/projects/{pid}/preview": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Project Preview */
        get: operations["project_preview_api_projects__pid__preview_get"];
        put?: never;
        /** Project Preview Action */
        post: operations["project_preview_action_api_projects__pid__preview_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/preview/{run_id}/qr": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Project Preview Qr */
        get: operations["project_preview_qr_api_projects__pid__preview__run_id__qr_get"];
        put?: never;
        post?: never;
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
    "/api/projects/{pid}/runs/{run_id}/install-link": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Create Install Link
         * @description Issue a 30-minute read-only LAN direct-install link and inline PNG QR code.
         */
        post: operations["create_install_link_api_projects__pid__runs__run_id__install_link_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/runs/{run_id}/ipa": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Ipa Download
         * @description Serve an offered `.ipa` either via 5-minute OTA token (`appstored`) or logged-in session.
         */
        get: operations["ipa_download_api_projects__pid__runs__run_id__ipa_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/runs/{run_id}/ipa/manifest.plist": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Ipa Manifest
         * @description Apple OTA installation manifest fetched by iOS `appstored` (authenticated via 5-min token).
         */
        get: operations["ipa_manifest_api_projects__pid__runs__run_id__ipa_manifest_plist_get"];
        put?: never;
        post?: never;
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/runs/{run_id}/ipa/ota-token": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        get?: never;
        put?: never;
        /**
         * Ipa Ota Token
         * @description Issue a 5-minute single-run OTA token for iPhone Safari (`itms-services://`).
         */
        post: operations["ipa_ota_token_api_projects__pid__runs__run_id__ipa_ota_token_post"];
        delete?: never;
        options?: never;
        head?: never;
        patch?: never;
        trace?: never;
    };
    "/api/projects/{pid}/runs/{run_id}/ipa/qr.png": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Ipa Qr
         * @description QR code pointing to `{project.url}/bugs/{number}?ipa={run_id}` (encodes no credential).
         */
        get: operations["ipa_qr_api_projects__pid__runs__run_id__ipa_qr_png_get"];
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
         * @description Admins get a scrubbed preview log tail. Members get a summary of a visible
         *     current project preview only. Repair logs stay on the Mac.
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
    "/api/projects/{pid}/runs/{run_id}/preview/qr.png": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /**
         * Static Preview Qr
         * @description QR code pointing directly to an active LAN HTTPS static preview for mobile testing.
         */
        get: operations["static_preview_qr_api_projects__pid__runs__run_id__preview_qr_png_get"];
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
    "/api/runs/page": {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        /** Run Page */
        get: operations["run_page_api_runs_page_get"];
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
            /**
             * Thinking
             * @default false
             */
            thinking?: boolean;
            /** Thinking Levels */
            thinking_levels?: ("off" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max")[];
        };
        /**
         * AgentPluginInfo
         * @description 外部 AI 助手插件（Plugin / Skill / MCP）接入元数据。
         */
        AgentPluginInfo: {
            /** Base Url */
            base_url: string;
            /**
             * Ca Available
             * @default false
             */
            ca_available?: boolean;
            /**
             * Ca Setup Url
             * @default
             */
            ca_setup_url?: string;
            /**
             * Download Url
             * @default /api/agent-plugin.zip
             */
            download_url?: string;
            /**
             * Entry
             * @default lan
             * @enum {string}
             */
            entry?: "lan" | "external";
            /**
             * Loopback Only
             * @default false
             */
            loopback_only?: boolean;
            /** Mcp Url */
            mcp_url: string;
            /**
             * Trusted Cert
             * @default false
             */
            trusted_cert?: boolean;
        };
        /** AgentSettings */
        AgentSettings: {
            /** Active */
            active: string;
            /** Description Model */
            description_model: string;
            /** Favorites */
            favorites: string[];
            /** Interval Minutes */
            interval_minutes: number;
            /** Next Scan At */
            next_scan_at: string;
            /** Options */
            options: components["schemas"]["AgentOption"][];
            /**
             * Thinking Level
             * @default medium
             * @enum {string}
             */
            thinking_level?: "off" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max";
            /**
             * Timeout Minutes
             * @default 15
             */
            timeout_minutes?: number;
        };
        /** AgentUpdate */
        AgentUpdate: {
            /** Active */
            active?: string | null;
            /** Description Model */
            description_model?: string | null;
            /** Favorites */
            favorites?: string[] | null;
            /** Interval Minutes */
            interval_minutes?: number | null;
            /** Thinking Level */
            thinking_level?: ("off" | "minimal" | "low" | "medium" | "high" | "xhigh" | "max") | null;
            /** Timeout Minutes */
            timeout_minutes?: number | null;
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
        /** BugListItem */
        BugListItem: {
            /** Created At */
            created_at: string;
            /** Description */
            description: string;
            /** Device */
            device: string;
            /** Expected */
            expected: string;
            /** Merge Hint */
            merge_hint?: ("manual" | "waiting" | "manually_merged") | null;
            /** Module */
            module: string;
            /** Number */
            number: number;
            preview_hint?: components["schemas"]["PreviewHint"] | null;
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
        /** BugPage */
        BugPage: {
            /** Available */
            available: number;
            /** Bugs */
            bugs: components["schemas"]["BugListItem"][];
            /**
             * Next Cursor
             * @default
             */
            next_cursor?: string;
            /** Reporters */
            reporters: {
                [key: string]: string;
            };
            /** Total */
            total: number;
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
            ios?: components["schemas"]["IosPreview"] | null;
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
        /** ConflictProgress */
        ConflictProgress: {
            /** Branch */
            branch: string;
            /** Merge Id */
            merge_id: number | null;
            /** Written */
            written: boolean;
        };
        /** DescriptionChoice */
        DescriptionChoice: {
            /** Label */
            label: string;
            /** Text */
            text: string;
        };
        /** DescriptionDraft */
        DescriptionDraft: {
            /** Description */
            description: string;
            /**
             * Needs Details
             * @default false
             */
            needs_details?: boolean;
            question?: components["schemas"]["DescriptionQuestion"] | null;
        };
        /** DescriptionQuestion */
        DescriptionQuestion: {
            /** Choices */
            choices: components["schemas"]["DescriptionChoice"][];
            /** Text */
            text: string;
        };
        /** DescriptionRequest */
        DescriptionRequest: {
            /** Description */
            description: string;
            /** Provider */
            provider: string;
        };
        /** Detail */
        Detail: {
            bug: components["schemas"]["Bug"];
            conflict_progress?: components["schemas"]["ConflictProgress"] | null;
            /** Conflict Run Id */
            conflict_run_id?: number | null;
            /** Events */
            events: components["schemas"]["Event"][];
            /** Merge Hint */
            merge_hint?: ("manual" | "waiting" | "manually_merged") | null;
            preview?: components["schemas"]["Preview"];
            repair_risk?: components["schemas"]["RepairRisk"] | null;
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
        /**
         * InstallLink
         * @description 30 分钟有效的局域网免登直装链接与内嵌 PNG 二维码。
         */
        InstallLink: {
            /** Expires At */
            expires_at: string;
            /** Install Url */
            install_url: string;
            /**
             * Platform
             * @enum {string}
             */
            platform: "android" | "ios";
            /** Qr Data Url */
            qr_data_url: string;
            /** Run Id */
            run_id: number;
            /**
             * Trusted Cert
             * @default false
             */
            trusted_cert?: boolean;
        };
        /**
         * InstallLinkRequest
         * @description 签发 30 分钟局域网免登直装二维码的参数。
         */
        InstallLinkRequest: {
            /** Platform */
            platform?: ("android" | "ios") | null;
            /**
             * Revoke Previous
             * @default false
             */
            revoke_previous?: boolean;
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
        /** IosPreview */
        IosPreview: {
            /**
             * Build Number
             * @default
             */
            build_number?: string;
            /**
             * Bundle Id
             * @default
             */
            bundle_id?: string;
            /**
             * Cert Sha256
             * @default
             */
            cert_sha256?: string;
            /**
             * Device Count
             * @default 0
             */
            device_count?: number;
            /**
             * Download Url
             * @default
             */
            download_url?: string;
            /**
             * Export Method
             * @default development
             * @enum {string}
             */
            export_method?: "development" | "ad-hoc" | "enterprise";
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
             * Profile Expires At
             * @default
             */
            profile_expires_at?: string;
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
             * Team Id
             * @default
             */
            team_id?: string;
            /**
             * Version Name
             * @default
             */
            version_name?: string;
        };
        /** IosProject */
        IosProject: {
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
             * Bundle Id
             * @default
             */
            bundle_id?: string;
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
         * IpaOtaLink
         * @description 供 iPhone Safari 唤起无线 OTA 安装的短期签名链接。
         */
        IpaOtaLink: {
            /** Expires At */
            expires_at: string;
            /** Install Url */
            install_url: string;
            /** Manifest Url */
            manifest_url: string;
        };
        /**
         * IpaUpload
         * @description 一份已通过校验、等待随发布复测一起附上的 iOS 安装包。
         */
        IpaUpload: {
            /** Build Number */
            build_number: string;
            /** Bundle Id */
            bundle_id: string;
            /**
             * Device Count
             * @default 0
             */
            device_count?: number;
            /**
             * Export Method
             * @enum {string}
             */
            export_method: "development" | "ad-hoc" | "enterprise";
            /** Label */
            label: string;
            /**
             * Profile Expires At
             * @default
             */
            profile_expires_at?: string;
            /** Sha256 */
            sha256: string;
            /** Size */
            size: number;
            /**
             * Team Id
             * @default
             */
            team_id?: string;
            /** Token */
            token: string;
            /** Version Name */
            version_name: string;
        };
        /**
         * LanCertInfo
         * @description BugPilot 局域网公开根证书（仅公钥）及设备安装引导信息。
         */
        LanCertInfo: {
            /** Available */
            available: boolean;
            /**
             * Cer Url
             * @default
             */
            cer_url?: string;
            /**
             * Crt Url
             * @default
             */
            crt_url?: string;
            /**
             * Fingerprint
             * @default
             */
            fingerprint?: string;
            /**
             * Linux Command
             * @default
             */
            linux_command?: string;
            /**
             * Loopback Only
             * @default false
             */
            loopback_only?: boolean;
            /**
             * Mac Command
             * @default
             */
            mac_command?: string;
            /**
             * Mobileconfig Url
             * @default
             */
            mobileconfig_url?: string;
            /**
             * Not After
             * @default
             */
            not_after?: string;
            /**
             * Not Before
             * @default
             */
            not_before?: string;
            /**
             * Qr Url
             * @default
             */
            qr_url?: string;
            /**
             * Setup Url
             * @default
             */
            setup_url?: string;
            /**
             * Sha256
             * @default
             */
            sha256?: string;
            /**
             * Short Code
             * @default
             */
            short_code?: string;
            /**
             * Subject
             * @default
             */
            subject?: string;
            /**
             * Trusted Domain
             * @default
             */
            trusted_domain?: string;
            /**
             * Windows Command
             * @default
             */
            windows_command?: string;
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
        /** MergeConflict */
        MergeConflict: {
            /** Branch */
            branch: string;
            /** Files */
            files: string[];
            /** Revision */
            revision: string;
            /** Run Id */
            run_id: number;
            /** Target */
            target: string;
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
            /**
             * Cooldown Reason
             * @default
             */
            cooldown_reason?: string;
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
             * Group Warning
             * @default
             */
            group_warning?: string;
            /**
             * Last Attempt At
             * @default
             */
            last_attempt_at?: string;
            /**
             * Last Error
             * @default
             */
            last_error?: string;
            /**
             * Last Failure At
             * @default
             */
            last_failure_at?: string;
            /**
             * Last Success At
             * @default
             */
            last_success_at?: string;
            /**
             * Mail Cooldown Reason
             * @default
             */
            mail_cooldown_reason?: string;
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
             * Mail Last Attempt At
             * @default
             */
            mail_last_attempt_at?: string;
            /**
             * Mail Last Error
             * @default
             */
            mail_last_error?: string;
            /**
             * Mail Last Failure At
             * @default
             */
            mail_last_failure_at?: string;
            /**
             * Mail Last Success At
             * @default
             */
            mail_last_success_at?: string;
            /**
             * Mail Next Retry At
             * @default
             */
            mail_next_retry_at?: string;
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
             * Next Retry At
             * @default
             */
            next_retry_at?: string;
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
             * Access
             * @default lan
             * @enum {string}
             */
            access?: "loopback" | "lan";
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
             * Can Merge On Close
             * @default false
             */
            can_merge_on_close?: boolean;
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
             * Has Log
             * @default false
             */
            has_log?: boolean;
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
            /**
             * Qr Url
             * @default
             */
            qr_url?: string;
            /** Repair Run Id */
            repair_run_id?: number | null;
            /**
             * Revision
             * @default
             */
            revision?: string;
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
        /** PreviewHint */
        PreviewHint: {
            /**
             * Channel
             * @enum {string}
             */
            channel: "preview" | "wechat" | "android" | "ios" | "multi";
            /**
             * Count
             * @default 1
             */
            count?: number;
            /**
             * State
             * @enum {string}
             */
            state: "failed" | "queued" | "starting" | "building" | "uploading";
        };
        /** ProfileUpdate */
        ProfileUpdate: {
            /** Name */
            name: string;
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
            ios?: components["schemas"]["IosProject"] | null;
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
            /** Recommended Previews */
            recommended_previews?: ("wechat" | "android" | "ios" | "static")[];
            /** Repos */
            repos: components["schemas"]["Repo"][];
            static_preview?: components["schemas"]["StaticPreviewProject"] | null;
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
        /** ProjectBuildPreview */
        ProjectBuildPreview: {
            android?: components["schemas"]["AndroidPreview"] | null;
            /**
             * Auto
             * @default false
             */
            auto?: boolean;
            /** Branch */
            branch: string;
            /** Build Ready */
            build_ready: boolean;
            /**
             * Can View Log
             * @default false
             */
            can_view_log?: boolean;
            /** Commit */
            commit: string;
            /** Configured */
            configured: boolean;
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
            ios?: components["schemas"]["IosPreview"] | null;
            /**
             * Platform
             * @enum {string}
             */
            platform: "static" | "wechat" | "android" | "ios";
            /**
             * Reserved
             * @default false
             */
            reserved?: boolean;
            /** Run Id */
            run_id?: number | null;
            /** Source Current */
            source_current?: boolean | null;
            static?: components["schemas"]["StaticProjectPreview"] | null;
            /**
             * Status
             * @default idle
             * @enum {string}
             */
            status?: "idle" | "queued" | "building" | "uploading" | "ready" | "failed" | "stopped";
            wechat?: components["schemas"]["WechatPreview"] | null;
        };
        /** ProjectPreview */
        ProjectPreview: {
            /** Branch */
            branch: string;
            /** Commit */
            commit: string;
            /** Error */
            error: string;
            /** Platforms */
            platforms: components["schemas"]["ProjectBuildPreview"][];
        };
        /** ProjectPreviewAction */
        ProjectPreviewAction: {
            /**
             * Action
             * @enum {string}
             */
            action: "start" | "stop" | "refresh_qr";
            /**
             * Expected Commit
             * @default
             */
            expected_commit?: string;
            /** Expected Run Id */
            expected_run_id: number | null;
            /** Expected Status */
            expected_status?: ("idle" | "queued" | "building" | "uploading" | "ready" | "failed" | "stopped") | null;
            /**
             * Platform
             * @enum {string}
             */
            platform: "static" | "wechat" | "android" | "ios";
        };
        /** RepairRisk */
        RepairRisk: {
            /** Matches */
            matches: components["schemas"]["RiskMatch"][];
            /** Revision */
            revision: string;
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
        /** RiskMatch */
        RiskMatch: {
            /** Keywords */
            keywords: string[];
            /** Source */
            source: string;
            /** Text */
            text: string;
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
            /**
             * Ipa
             * @default false
             */
            ipa?: boolean;
            /** Merge Hint */
            merge_hint?: "manually_merged" | null;
            /** Number */
            number: number | null;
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
        /** RunPage */
        RunPage: {
            /** Next Before */
            next_before: number | null;
            /** Running Count */
            running_count: number;
            /** Runs */
            runs: components["schemas"]["Run"][];
            /** Total */
            total: number;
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
            /** Ios Auto Build */
            ios_auto_build?: boolean | null;
            /** Ios Enabled */
            ios_enabled?: boolean | null;
            /** Main Branch */
            main_branch?: string | null;
            /** Model Data Paths */
            model_data_paths?: string[] | null;
            /** Name */
            name?: string | null;
            /** Notify Events */
            notify_events?: string[] | null;
            /** Repo Paths */
            repo_paths?: string[] | null;
            /** Shared Repos */
            shared_repos?: {
                [key: string]: string[];
            } | null;
            /** Static Preview Auto Preview */
            static_preview_auto_preview?: boolean | null;
            /** Static Preview Enabled */
            static_preview_enabled?: boolean | null;
            /** Wechat Auto Preview */
            wechat_auto_preview?: boolean | null;
            /** Wechat Enabled */
            wechat_enabled?: boolean | null;
            /** Wechat Expected Placeholder */
            wechat_expected_placeholder?: boolean | null;
            /** Wecom Chat Name */
            wecom_chat_name?: string | null;
            /** Wecom Chatid */
            wecom_chatid?: string | null;
        };
        /** StaticPreviewProject */
        StaticPreviewProject: {
            /**
             * Access
             * @default loopback
             * @enum {string}
             */
            access?: "loopback" | "lan";
            /**
             * Auto Preview
             * @default false
             */
            auto_preview?: boolean;
            /**
             * Build Network
             * @default
             */
            build_network?: string;
            /**
             * Configured
             * @default false
             */
            configured?: boolean;
            /**
             * Dir
             * @default .
             */
            dir?: string;
            /**
             * Dist
             * @default
             */
            dist?: string;
            /**
             * Enabled
             * @default false
             */
            enabled?: boolean;
            /**
             * Install Network
             * @default
             */
            install_network?: string;
            /**
             * Mode
             * @default
             */
            mode?: string;
            /**
             * Reasons
             * @default []
             */
            reasons?: string[];
            /**
             * Script
             * @default
             */
            script?: string;
            /**
             * Single Repo
             * @default false
             */
            single_repo?: boolean;
            /**
             * Spa
             * @default true
             */
            spa?: boolean;
            /**
             * Watch
             * @default []
             */
            watch?: string[];
        };
        /** StaticProjectPreview */
        StaticProjectPreview: {
            /**
             * Access
             * @default loopback
             * @enum {string}
             */
            access?: "loopback" | "lan";
            /**
             * Dist
             * @default
             */
            dist?: string;
            /**
             * Mode
             * @default node
             * @enum {string}
             */
            mode?: "direct" | "script" | "node";
            /**
             * Qr Url
             * @default
             */
            qr_url?: string;
            /**
             * Trusted Cert
             * @default false
             */
            trusted_cert?: boolean;
            /**
             * Url
             * @default
             */
            url?: string;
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
            /**
             * Entry
             * @default lan
             * @enum {string}
             */
            entry?: "lan" | "external";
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
            action: "release" | "close" | "cancel_merge" | "resolve_conflict" | "reopen" | "retry" | "approve_repair" | "manual" | "more" | "start_preview" | "stop_preview" | "refresh_qr";
            /**
             * Apk
             * @default
             */
            apk?: string;
            /** Expected Revision */
            expected_revision?: string | null;
            /** Expected Run Id */
            expected_run_id?: number | null;
            /**
             * Ipa
             * @default
             */
            ipa?: string;
            /** Merge */
            merge?: boolean | null;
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
            /**
             * Entry
             * @default lan
             * @enum {string}
             */
            entry?: "lan" | "external";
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
    agent_plugin_info_api_agent_plugin_get: {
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
                    "application/json": components["schemas"]["AgentPluginInfo"];
                };
            };
        };
    };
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
    bug_page_api_bugs_get: {
        parameters: {
            query?: {
                project_id?: string | null;
                status?: "" | "open" | "pending" | "fixing" | "modified" | "retest" | "closed" | "more" | "manual";
                priority?: number | null;
                reporter_id?: number | null;
                q?: string;
                limit?: number;
                page?: number;
                cursor?: string;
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
                    "application/json": components["schemas"]["BugPage"];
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
    lan_cert_info_api_lan_cert_get: {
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
                    "application/json": components["schemas"]["LanCertInfo"];
                };
            };
        };
    };
    lan_cert_qr_api_lan_cert_qr_png_get: {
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
    update_me_api_me_patch: {
        parameters: {
            query?: never;
            header?: never;
            path?: never;
            cookie?: never;
        };
        requestBody: {
            content: {
                "application/json": components["schemas"]["ProfileUpdate"];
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
    merge_conflict_api_projects__pid__bugs__number__merge_conflict_get: {
        parameters: {
            query: {
                run_id: number;
            };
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
                    "application/json": components["schemas"]["MergeConflict"];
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
    description_provider_api_projects__pid__description_assist_get: {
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
                    "application/json": string | null;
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
    assist_description_api_projects__pid__description_assist_post: {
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
                "application/json": components["schemas"]["DescriptionRequest"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["DescriptionDraft"];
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
    ipa_upload_api_projects__pid__ipa_post: {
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
                    "application/json": components["schemas"]["IpaUpload"];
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
    ipa_forget_api_projects__pid__ipa__token__delete: {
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
    project_preview_api_projects__pid__preview_get: {
        parameters: {
            query?: {
                include_progress?: boolean;
            };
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
                    "application/json": components["schemas"]["ProjectPreview"];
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
    project_preview_action_api_projects__pid__preview_post: {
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
                "application/json": components["schemas"]["ProjectPreviewAction"];
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["ProjectPreview"];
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
    project_preview_qr_api_projects__pid__preview__run_id__qr_get: {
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
    create_install_link_api_projects__pid__runs__run_id__install_link_post: {
        parameters: {
            query?: never;
            header?: never;
            path: {
                pid: string;
                run_id: number;
            };
            cookie?: never;
        };
        requestBody?: {
            content: {
                "application/json": components["schemas"]["InstallLinkRequest"] | null;
            };
        };
        responses: {
            /** @description Successful Response */
            200: {
                headers: {
                    [name: string]: unknown;
                };
                content: {
                    "application/json": components["schemas"]["InstallLink"];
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
    ipa_download_api_projects__pid__runs__run_id__ipa_get: {
        parameters: {
            query?: {
                token?: string;
            };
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
    ipa_manifest_api_projects__pid__runs__run_id__ipa_manifest_plist_get: {
        parameters: {
            query?: {
                token?: string;
            };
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
    ipa_ota_token_api_projects__pid__runs__run_id__ipa_ota_token_post: {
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
                    "application/json": components["schemas"]["IpaOtaLink"];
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
    ipa_qr_api_projects__pid__runs__run_id__ipa_qr_png_get: {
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
    static_preview_qr_api_projects__pid__runs__run_id__preview_qr_png_get: {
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
    run_page_api_runs_page_get: {
        parameters: {
            query?: {
                project_id?: string | null;
                limit?: number;
                before?: number | null;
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
                    "application/json": components["schemas"]["RunPage"];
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
