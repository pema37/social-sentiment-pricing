'use client';

// The "Profile Information" form of Settings > Profile: the account's name and e-mail address.
//
// SECURITY (2026-12-23): a new address needs the account's current password (PATCH /users/me
// answers 400 without it): password resets go to that address from then on. The field appears
// once the address in the form differs from the account's, and its value goes with the address
// only.

import { useState } from 'react';
import Link from 'next/link';
import { Card, CardTitle } from '@/components/ui';
import { Button } from '@/components/ui/Button';
import { Input } from '@/components/ui/Input';
import { User, Mail, Lock, Save } from 'lucide-react';
import { useAuthStore } from '@/lib/stores/auth-store';
import { NOTIFICATION_SETTINGS_PATH, unconfirmedAddress } from '@/lib/domain/email-confirmation';
import { useUpdateProfile } from '@/lib/hooks/use-user';
import type { UpdateProfileRequest } from '@/types';

/** The API compares addresses without regard to case: another spelling of the same one is no change. */
function isAnotherAddress(typed: string, current: string | undefined): boolean {
  return typed.trim().toLowerCase() !== (current ?? '').toLowerCase();
}

export function ProfileForm() {
  const { user } = useAuthStore();
  const updateProfile = useUpdateProfile();

  const [fullName, setFullName] = useState(user?.full_name || '');
  const [email, setEmail] = useState(user?.email || '');
  const [currentPassword, setCurrentPassword] = useState('');
  // The new address a confirmation link goes to, after a change of address (BUG-914).
  const [linkGoesTo, setLinkGoesTo] = useState<string | null>(null);

  const nameChanges = fullName !== (user?.full_name ?? '');
  const emailChanges = isAnotherAddress(email, user?.email);

  const handleEmailChange = (value: string) => {
    setEmail(value);
    if (!isAnotherAddress(value, user?.email)) setCurrentPassword(''); // its field goes away
  };

  const handleSubmit = (e: React.FormEvent) => {
    e.preventDefault();

    const updates: UpdateProfileRequest = {};
    if (nameChanges) {
      updates.full_name = fullName;
    }
    if (emailChanges) {
      updates.email = email;
      updates.current_password = currentPassword;
    }

    if (Object.keys(updates).length > 0) {
      setLinkGoesTo(null);
      updateProfile.mutate(updates, {
        onSuccess: (account) => {
          setCurrentPassword('');
          if (updates.email) setLinkGoesTo(unconfirmedAddress(account));
          updateProfile.reset(); // drops the request, which holds the password
        },
      });
    }
  };

  return (
    <Card>
      <CardTitle>Profile Information</CardTitle>
      <p className="text-sm text-gray-500 mt-1">
        Update your personal information
      </p>

      <form onSubmit={handleSubmit} className="mt-6 space-y-4">
        <div>
          <label htmlFor="fullName" className="block text-sm font-medium text-gray-700 mb-1">
            Full Name
          </label>
          <div className="relative">
            <User className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
            <Input
              id="fullName"
              type="text"
              value={fullName}
              onChange={(e) => setFullName(e.target.value)}
              className="pl-10"
              placeholder="Enter your full name"
            />
          </div>
        </div>

        <div>
          <label htmlFor="email" className="block text-sm font-medium text-gray-700 mb-1">
            Email Address
          </label>
          <div className="relative">
            <Mail className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
            <Input
              id="email"
              type="email"
              // Said, or a password manager may take the field before the password for the user
              // name and put the saved address back over the new one.
              autoComplete="email"
              value={email}
              onChange={(e) => handleEmailChange(e.target.value)}
              className="pl-10"
              placeholder="Enter your email"
            />
          </div>
        </div>

        {emailChanges && (
          <div>
            <label htmlFor="currentPassword" className="block text-sm font-medium text-gray-700 mb-1">
              Current Password
            </label>
            <div className="relative">
              <Lock className="absolute left-3 top-1/2 -translate-y-1/2 w-4 h-4 text-gray-400" />
              <Input
                id="currentPassword"
                type="password"
                autoComplete="current-password"
                required
                aria-describedby="currentPasswordReason"
                value={currentPassword}
                onChange={(e) => setCurrentPassword(e.target.value)}
                className="pl-10"
                placeholder="Enter current password"
              />
            </div>
            <p id="currentPasswordReason" className="text-xs text-gray-500 mt-1">
              Needed to change your email address, which is where password resets are sent
            </p>
          </div>
        )}

        {linkGoesTo && (
          <p role="status" className="p-3 bg-blue-50 border border-blue-200 rounded-lg text-sm text-blue-700">
            We are sending a confirmation link to <strong className="break-all">{linkGoesTo}</strong>. Alert emails
            can be sent there once you have confirmed it. No email after a few minutes? Send it again from{' '}
            <Link href={NOTIFICATION_SETTINGS_PATH} className="font-medium underline">
              Settings → Notifications
            </Link>
            .
          </p>
        )}

        <div className="pt-4">
          <Button
            type="submit"
            disabled={!(nameChanges || emailChanges) || updateProfile.isPending}
          >
            <Save className="w-4 h-4 mr-2" />
            {updateProfile.isPending ? 'Saving...' : 'Save Changes'}
          </Button>
        </div>
      </form>
    </Card>
  );
}
